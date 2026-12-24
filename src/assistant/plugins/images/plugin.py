"""Images (``plugins: [images]``; settings in ``config/images.yaml``): pictures from a description, made on the Mac
with mflux (FLUX on MLX) when it's installed, or by OpenAI's image API, saved as artifacts that open in the window and
on the owner's devices.

Guarantees:
- Local first: with ``engine: auto`` the prompt leaves the Mac only when mflux isn't installed and an OpenAI key is,
  and cloud generation goes through the gatekeeper (``image.cloud``, with a daily limit).
- The prompt reaches mflux on standard input, never in its arguments, which other programs can see.
- Only PNG output is accepted and saved.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ...core.gate import Outbound
from ...core.plugin import Action, Check, Plugin, PluginContext, Reply, Result, Setup, Task
from ...core.plugin_config import load_section
from ...core.settings import ConfigError

PNG = b"\x89PNG\r\n\x1a\n"


class ImageSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    engine: Literal["auto", "mflux", "openai"] = "auto"
    mflux_command: str = "mflux-generate"
    mflux_model: str = "schnell"
    steps: int = 2
    quantize: int = 8
    size: str = "1024x1024"
    openai_model: str = "gpt-image-2.5-flare"


TEMPLATE = """\
# Images from a description. Local first: install mflux with `uv tool install --upgrade mflux`.
engine: auto                    # auto (mflux when installed, else OpenAI), mflux, or openai
mflux_command: mflux-generate
mflux_model: schnell            # schnell is fast (2 to 4 steps); dev is slower and finer (20 to 25)
steps: 2
quantize: 8
size: 1024x1024
openai_model: gpt-image-2.5-flare   # used only when mflux isn't installed, or with engine: openai
"""


class ImageError(RuntimeError):
    """No image could be made; the message says why."""


class ImagesPlugin(Plugin):
    name = "images"
    title = "Images"

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self.path = Path(ctx.home) / "config" / "images.yaml"
        self._ensure()
        self._count = 0

    def _ensure(self) -> None:
        """Write the settings file from its template now, so the owner can edit it before first use."""
        with contextlib.suppress(ConfigError):
            self.settings()

    def settings(self) -> ImageSettings:
        return load_section(self.path, ImageSettings, TEMPLATE)

    def actions(self) -> list[Action]:
        return [Action("make", "Make an image from a description", slots=("prompt",), run=self._start,
                       quick=(r"(?:make|create|generate|draw|paint) (?:me )?(?:an? )?(?:image|picture|drawing|painting"
                              r"|photo|illustration|portrait) of (?P<prompt>.+)",))]

    def help(self) -> str:
        return "Say \"make an image of a lighthouse at dawn\"."

    def setup(self) -> Setup:
        return Setup(
            "Qwen makes images on this Mac with mflux (FLUX on MLX). Install it in Terminal with `uv tool install "
            "--upgrade mflux`; the first image downloads the model. Without mflux, an OpenAI key in "
            "~/assistant-home/.env makes them in the cloud instead, and Qwen asks before sending a description there.")

    def doctor(self) -> list[Check]:
        engine = self._engine(self.settings())
        return [Check("image engine", engine != "", engine or "none",
                      "Install mflux (uv tool install --upgrade mflux), or add OPENAI_API_KEY to .env.")]

    def _start(self, slots: Mapping[str, str]) -> Result:
        prompt = " ".join(slots.get("prompt", "").split()).rstrip(".")
        if not prompt:
            return Reply("What should the image show?", follow_up=True)
        self._count += 1
        return Task(f"image-{self._count}", lambda: self.make(prompt), "I'm making it; I'll tell you when it's ready.")

    def make(self, prompt: str) -> Reply:
        settings = self.settings()
        try:
            engine = self._engine(settings)
            if not engine:
                raise ImageError("I can't make images yet: install mflux, or add an OpenAI key.")
            image = self._mflux(prompt, settings) if engine == "mflux" else self._openai(prompt, settings)
        except ImageError as exc:
            return Reply(str(exc))
        if self.ctx.artifacts is None:
            return Reply("The image was made, but there's nowhere to keep it.")
        alt = re.sub(r"[\[\]()]", "", prompt)[:120]
        artifact = self.ctx.artifacts.save(f"Image: {prompt[:60]}", f"# {alt}\n\n![{alt}]({{image}})\n\nMade with "
                                           f"{engine}.", source=self.name, image=image)
        self.ctx.log.record(self.name, "made", engine=engine, name=artifact.name)
        return Reply("Your image is ready.", f"![{alt}](/artifacts/{artifact.name[:-3]}.png)\n\n"
                                             f"[Open it]({artifact.link})")

    def _engine(self, settings: ImageSettings) -> str:
        if settings.engine != "auto":
            return settings.engine
        if shutil.which(settings.mflux_command):
            return "mflux"
        return "openai" if os.environ.get("OPENAI_API_KEY") else ""

    def _mflux(self, prompt: str, settings: ImageSettings) -> bytes:
        width, _, height = settings.size.partition("x")
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "image.png"
            command = [settings.mflux_command, "--model", settings.mflux_model, "--prompt", "-", "--steps",
                       str(settings.steps), "--seed", str(random.randint(1, 2**31 - 1)), "-q", str(settings.quantize),
                       "--width", width, "--height", height or width, "--output", str(output)]
            try:
                done = subprocess.run(command, input=prompt, capture_output=True, text=True, timeout=900, check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ImageError(f"mflux didn't finish ({type(exc).__name__}).") from None
            if done.returncode != 0 or not output.exists():
                raise ImageError(f"mflux failed: {(done.stderr or done.stdout).strip()[-200:]}")
            return _png(output.read_bytes())

    def _openai(self, prompt: str, settings: ImageSettings) -> bytes:
        key = os.environ.get("OPENAI_API_KEY", "")
        if not key:
            raise ImageError("Making images with OpenAI needs OPENAI_API_KEY in ~/assistant-home/.env.")
        base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        outbound = Outbound("image.cloud", base, "make an image with OpenAI")
        if self.ctx.gate is not None and not (verdict := self.ctx.gate.check(outbound)).allowed:
            raise ImageError(verdict.reason)
        body = json.dumps({"model": settings.openai_model, "prompt": prompt, "n": 1, "size": settings.size})
        request = urllib.request.Request(f"{base}/images/generations", data=body.encode(), method="POST",
                                         headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=300) as reply:
                data = json.load(reply)
        except urllib.error.HTTPError as exc:
            raise ImageError(f"OpenAI refused the image (HTTP {exc.code}).") from None
        except (OSError, ValueError) as exc:
            raise ImageError(f"OpenAI couldn't be reached ({type(exc).__name__}).") from None
        try:
            image = _png(base64.b64decode(data["data"][0]["b64_json"]))
        except (KeyError, IndexError, TypeError, ValueError):
            raise ImageError("OpenAI's answer had no image in it.") from None
        if self.ctx.gate is not None:
            self.ctx.gate.done(outbound)
        return image


def _png(data: bytes) -> bytes:
    if not data.startswith(PNG):
        raise ImageError("The image engine returned something that isn't a PNG.")
    return data
