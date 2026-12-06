"""Stub mode (website#224): the shipped config, the deterministic rules, and a full job through `process`."""

import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from nacl.public import PrivateKey

from worker.resolve import resolve
from worker.stub import StubConfig, StubSteps, bucket_for, build_steps, clip_duration, dominant_colour, load_config
from worker.vision import sample_rgb
from tests.test_pipeline import FakeServer, FakeVault, make_job, make_photo_job, open_payload, run

SHIPPED = str(Path(__file__).resolve().parent.parent / "stub" / "cases.yaml")
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


@pytest.fixture
def config() -> StubConfig:
    # The shipped file, without the waiting.
    shipped = load_config(SHIPPED)
    return shipped.model_copy(update={"delays_s": shipped.delays_s.model_copy(update={"transcribing": 0, "extracting": 0})})


class FakeSearch:
    def __init__(self):
        self.queries: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        q, lang = request.url.params["q"], request.url.params["lang"]
        self.queries.append((q, lang))
        return httpx.Response(200, json=[{"ingredientId": q.replace(" ", "_"), "label": q}])


def stub_steps(settings, config, seconds=5.0, rgb=(200, 40, 40), search=None):
    async def duration(audio, _settings):
        return seconds

    async def pixels(image, side, _settings):
        return bytes(rgb) * side * side

    steps = StubSteps(settings, config, duration=duration, pixels=pixels)
    search = search or FakeSearch()
    steps.resolve = lambda extraction: resolve(extraction, settings, transport=httpx.MockTransport(search))
    return steps


# --- the shipped config --------------------------------------------------------------------------


def test_the_shipped_config_is_valid_and_covers_the_reviewed_cases():
    config = load_config(SHIPPED)
    by_colour = {c.name: c.case for c in config.photo.colours}
    assert {"red", "green", "white", "black"} <= set(by_colour)
    assert config.cases[by_colour["black"]].items == []
    assert config.cases[bucket_for(1, config.audio.buckets).case].error
    for colour in ("red", "green", "white"):
        assert 1 <= len(config.cases[by_colour[colour]].items) <= 4
    for seconds in (5, 15):
        assert 1 <= len(config.cases[bucket_for(seconds, config.audio.buckets).case].items) <= 4


# --- rules -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "seconds, case", [(0.5, "too_short"), (1.99, "too_short"), (2.0, "snack"), (9.9, "snack"), (10.0, "lunch"), (600, "lunch")]
)
def test_the_duration_picks_the_bucket(config, seconds, case):
    assert bucket_for(seconds, config.audio.buckets).case == case


@pytest.mark.parametrize(
    "rgb, name",
    [((210, 30, 30), "red"), ((40, 160, 50), "green"), ((250, 250, 250), "white"), ((0, 0, 0), "black"), ((120, 115, 110), "grey")],
)
def test_the_nearest_colour_of_most_pixels_wins(config, rgb, name):
    assert dominant_colour(bytes(rgb) * 100, config.photo.colours).name == name


def test_a_mostly_red_photo_is_red_even_with_a_white_border(config):
    pixels = bytes((200, 40, 40)) * 60 + bytes((240, 240, 240)) * 40
    assert dominant_colour(pixels, config.photo.colours).name == "red"


# --- a whole job, through the real pipeline -------------------------------------------------------


async def test_a_red_photo_gives_the_configured_foods_from_the_search(settings, config):
    inbox, server, vault, search = PrivateKey.generate(), FakeServer(), FakeVault(), FakeSearch()
    await run(make_photo_job(inbox), settings, stub_steps(settings, config, rgb=(200, 40, 40), search=search), server, vault)

    assert [name for name, _ in server.calls] == ["audio", "progress", "complete"]
    result = open_payload(vault, inbox)["result"]
    expected = config.cases["tomatoes"]
    assert result["transcript"] == expected.text and result["language"] == "en"
    assert [(i["raw_text"], i["quantity"], i["unit"]) for i in result["items"]] == [
        (i.raw_text, i.quantity, i.unit) for i in expected.items
    ]
    assert search.queries == [(i.query, "en") for i in expected.items]
    assert result["items"][0]["candidates"][0]["ingredient_id"] == "tomato"


async def test_a_black_photo_completes_with_no_food(settings, config):
    inbox, server, vault, search = PrivateKey.generate(), FakeServer(), FakeVault(), FakeSearch()
    await run(make_photo_job(inbox), settings, stub_steps(settings, config, rgb=(5, 5, 5), search=search), server, vault)
    payload = open_payload(vault, inbox)
    assert payload["status"] == "done" and payload["result"]["items"] == []
    assert server.sent("complete") == [{"delivery": "delivered"}] and search.queries == []


async def test_a_medium_clip_goes_through_both_stages(settings, config):
    inbox, server, vault = PrivateKey.generate(), FakeServer(), FakeVault()
    await run(make_job(inbox), settings, stub_steps(settings, config, seconds=5), server, vault)

    assert [b["status"] for b in server.sent("progress")] == ["transcribing", "extracting"]
    result = open_payload(vault, inbox)["result"]
    assert result["transcript"] == config.cases["snack"].text
    assert len(result["items"]) == len(config.cases["snack"].items)


async def test_a_long_clip_gives_the_other_meal(settings, config):
    inbox, server, vault = PrivateKey.generate(), FakeServer(), FakeVault()
    await run(make_job(inbox), settings, stub_steps(settings, config, seconds=15), server, vault)
    assert open_payload(vault, inbox)["result"]["transcript"] == config.cases["lunch"].text


async def test_a_short_clip_fails_with_the_configured_reason(settings, config):
    inbox, server, vault = PrivateKey.generate(), FakeServer(), FakeVault()
    await run(make_job(inbox), settings, stub_steps(settings, config, seconds=1), server, vault)

    reason = config.cases["too_short"].error
    assert server.sent("fail") == [{"error": reason}] and server.sent("complete") == []
    payload = open_payload(vault, inbox)
    assert payload["status"] == "failed" and payload["error"] == reason


# --- config validation ----------------------------------------------------------------------------


def _raw() -> dict:
    import yaml

    return yaml.safe_load(Path(SHIPPED).read_text())


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c["photo"]["colours"].append({"name": "blue", "rgb": [0, 0, 255], "case": "nope"}),
        lambda c: c["audio"]["buckets"].reverse(),
        lambda c: c["audio"]["buckets"].append({"max_s": 30, "case": "lunch"}),
        lambda c: c["cases"]["too_short"].update({"text": "oops"}),
        lambda c: c["cases"]["lunch"].update({"text": c["cases"]["snack"]["text"]}),
        lambda c: c["photo"]["colours"][0].update({"rgb": [300, 0, 0]}),
        lambda c: c["cases"]["snack"].update({"surprise": 1}),
        lambda c: c.pop("delays_s"),
    ],
)
def test_a_bad_config_is_refused(change):
    raw = _raw()
    change(raw)
    with pytest.raises(ValueError):
        StubConfig.model_validate(raw)


def test_stub_mode_without_a_config_file_does_not_start(settings):
    with pytest.raises(SystemExit):
        build_steps(settings.model_copy(update={"mode": "stub", "stub_config": "/nonexistent.yaml"}))


def test_stub_mode_with_the_shipped_file_builds_stub_steps(settings):
    assert isinstance(build_steps(settings.model_copy(update={"mode": "stub", "stub_config": SHIPPED})), StubSteps)


def test_local_mode_keeps_the_real_steps(settings):
    assert not isinstance(build_steps(settings), StubSteps)


# --- real decoding (ffmpeg) -----------------------------------------------------------------------


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *args], check=True)


@needs_ffmpeg
@pytest.mark.parametrize("seconds", [1, 5, 15])
async def test_the_duration_of_an_m4a_clip_like_the_apps_send(settings, tmp_path, seconds):
    clip = tmp_path / "meal.m4a"
    _ffmpeg("-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-ac", "1", "-ar", "16000", "-c:a", "aac", str(clip))
    assert abs(await clip_duration(clip.read_bytes(), settings) - seconds) < 0.2


@needs_ffmpeg
@pytest.mark.parametrize("colour, name", [("0xC82828", "red"), ("0x2E9A3C", "green"), ("0xF2F2F0", "white"), ("black", "black")])
async def test_the_dominant_colour_of_a_jpeg(settings, config, tmp_path, colour, name):
    photo = tmp_path / "meal.jpg"
    _ffmpeg("-f", "lavfi", "-i", f"color={colour}:s=1200x900", "-frames:v", "1", str(photo))
    pixels = await sample_rgb(photo.read_bytes(), config.photo.sample_px, settings)
    assert dominant_colour(pixels, config.photo.colours).name == name


def test_the_config_is_plain_data(config):
    # Everything the stub answers is in the file: dumping it back gives JSON-able data only.
    json.dumps(config.model_dump())
