import pytest

from jobpipe.plain import names_in, undash

NAMES = names_in(["https://github.com/ada/polars-can", "ECU-TEST", "Cross-Encoder Reranking"])


@pytest.mark.parametrize("text, expected", [
    ("2.3–4.9 mm over 0.75 – 6 m", "2.3 to 4.9 mm over 0.75 to 6 m"),
    ("IAV GmbH, 2024-2025", "IAV GmbH, 2024 to 2025"),
    ("B1 – working toward B2", "B1, working toward B2"),
    ("fast — and tested", "fast, and tested"), ("fast—and tested", "fast, and tested"),
    ("end-to-end, cross-platform CI", "end to end, cross platform CI"),
    ("High-Performance decoder", "High Performance decoder"),
    ("XML-based, LLM-driven", "XML based, LLM driven"),
    ("pre-built wheels, Non-linear", "prebuilt wheels, Nonlinear"),
    ("ECU-TEST, U-Net, RAFT-Stereo, YOLO11s-seg", "ECU-TEST, U-Net, RAFT-Stereo, YOLO11s-seg"),
    ("polars-can and scikit-learn", "polars-can and scikit-learn"),
    ("Cross-Encoder Reranking", "Cross Encoder Reranking"),
    ("see https://my-site.dev/a-long-name", "see https://my-site.dev/a-long-name"),
    ("me@some-firm.de", "me@some-firm.de"),
    ("hit@5 – 100 %", "hit@5 to 100 %"), ("", ""), (None, ""),
])
def test_english_has_no_dashes_outside_names_and_links(text, expected):
    assert undash(text, "en", NAMES) == expected


def test_german_keeps_the_hyphens_its_spelling_needs():
    text = "Kamera-, IMU- und CAN-Daten – 2,3–4,9 mm, WebRTC-Audio-/Videodaten"
    assert undash(text, "de") == (
        "Kamera-, IMU- und CAN-Daten, 2,3 bis 4,9 mm, WebRTC-Audio-/Videodaten")


def test_a_title_gets_a_colon():
    assert undash("polars-can — Fast Decoder", "en", NAMES, ": ") == "polars-can: Fast Decoder"
