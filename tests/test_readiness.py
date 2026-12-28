import asyncio

import httpx
import pytest
from nacl.public import PrivateKey

from tests.test_pipeline import FakeServer, FakeVault, make_photo_job, run
from worker import main
from worker.extract import ModelUnavailable, chat_json
from worker.pipeline import Steps
from worker.readiness import models_unready
from worker.schemas import Extraction


def model_server(ids: list[str]):
    return httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [{"id": i} for i in ids]}))


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


async def test_ready_when_the_server_offers_every_model_used(settings):
    assert await models_unready(settings, model_server([settings.llm_model, "other"])) is None


async def test_unready_when_the_model_server_does_not_answer(settings):
    reason = await models_unready(settings, httpx.MockTransport(unreachable))
    assert reason == "model server unreachable (ConnectError)"


async def test_unready_when_a_model_used_is_missing(settings):
    settings = settings.model_copy(update={"vision_model": "vision-model"})
    reason = await models_unready(settings, model_server([settings.llm_model]))
    assert reason == "model server does not offer vision-model"


async def test_an_unreachable_model_server_is_told_apart_from_a_bad_answer(settings):
    with pytest.raises(ModelUnavailable):
        await chat_json([], {}, Extraction, "m", settings, httpx.MockTransport(unreachable))


async def test_a_job_whose_model_vanished_is_neither_failed_nor_answered(settings):
    """The lease is left to expire, so the server requeues the job (bounded by its attempt cap)."""
    steps = Steps.__new__(Steps)

    async def see(image: bytes):
        raise ModelUnavailable("model server unreachable (ConnectError)")

    steps.see = see
    server, vault = FakeServer(), FakeVault()
    await run(make_photo_job(PrivateKey.generate()), settings, steps, server, vault)
    assert server.sent("fail") == [] and server.sent("complete") == []
    assert vault.requests == []


async def test_no_job_is_claimed_while_the_models_are_unready(settings):
    settings = settings.model_copy(update={"ready_retry_s": 0.01})
    stop = asyncio.Event()
    checks = 0

    class Unready(Steps):
        def __init__(self):
            pass

        async def unready(self):
            nonlocal checks
            checks += 1
            if checks >= 3:
                stop.set()
            return "model server unreachable (ConnectError)"

    class NoClaim:
        async def claim(self):
            raise AssertionError("claimed a job while the models were down")

    await asyncio.wait_for(main.run(settings, NoClaim(), stop, Unready()), 2)
    assert checks == 3
