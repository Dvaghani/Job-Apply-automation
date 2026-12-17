const DEFAULTS = { server: "http://127.0.0.1:5000", token: "" };

const serverInput = document.getElementById("server");
const tokenInput = document.getElementById("token");
const say = document.getElementById("say");

function report(text, ok) {
  say.textContent = text;
  say.className = ok ? "ok" : "bad";
}

chrome.storage.sync.get(DEFAULTS).then((stored) => {
  serverInput.value = stored.server || DEFAULTS.server;
  tokenInput.value = stored.token || "";
});

document.getElementById("save").addEventListener("click", async () => {
  await chrome.storage.sync.set({
    server: serverInput.value.trim() || DEFAULTS.server,
    token: tokenInput.value.trim(),
  });
  report("Saved.", true);
});

// Firefox grants an extension's host permissions only when asked, and a
// browser asks only during a click: so the Test button asks. Chrome has
// already granted host_permissions at install and rejects permissions.request()
// for non-optional origins, so check contains() first.
const LOCAL = ["http://127.0.0.1:5000/*", "http://localhost:5000/*"];

async function allowLocalServer() {
  if (!chrome.permissions) return true;
  try {
    if (chrome.permissions.contains && await chrome.permissions.contains({ origins: LOCAL })) {
      return true;
    }
  } catch (e) { /* fall through to request */ }
  if (!chrome.permissions.request) return true;
  try {
    return await chrome.permissions.request({ origins: LOCAL });
  } catch (e) {
    // Chrome throws when origins are declared in host_permissions rather than
    // optional_host_permissions; let the actual ping decide.
    return true;
  }
}

document.getElementById("test").addEventListener("click", async () => {
  // First, while this is still the click: the browser refuses it later.
  const allowed = await allowLocalServer();
  if (!allowed) {
    report("The browser did not allow the extension to reach jobpipe at 127.0.0.1. " +
           "Click Test connection again and choose Allow.", false);
    return;
  }
  // Save first: testing what is on screen rather than what is stored is the
  // difference between a useful test and a confusing one.
  await chrome.storage.sync.set({
    server: serverInput.value.trim() || DEFAULTS.server,
    token: tokenInput.value.trim(),
  });
  report("Checking…", true);
  let result;
  try {
    result = await chrome.runtime.sendMessage({ type: "ping" });
  } catch (e) {
    report(e && e.message ? e.message : "No reply from the extension.", false);
    return;
  }
  if (!result || result.error) {
    report(result ? result.error : "No reply from the extension.", false);
    return;
  }
  report(`Connected. ${result.approved} approved job(s).`, true);
});
