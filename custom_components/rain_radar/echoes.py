"""Learns which places always echo, such as hills and towers. No Home Assistant here.

Comparing the last few frames only finds echoes that hold still. Those of towers
flicker, but they come back in the same pixels every day, also when it is dry.
"""

import base64
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
import zlib

import numpy as np

from .radar import VIEW, with_neighbours

ECHO = 0.2  # mm/h, from where a pixel counts as echoing
MIN_FRAMES = 72  # half a day
MEMORY = 432  # three days
QUIET = 0.03  # with more rain than this in view, a frame teaches nothing
OFTEN = 0.25  # the share of quiet frames in which such a place echoes
SOMETIMES = 0.05  # enough for the pixels next to it, which flicker more
STRONGER_DB = 8  # rain that is this much stronger than the usual echo still counts
AROUND = 10  # pixels
RAIN_AROUND = 0.3  # with this much rain around it, the place is probably wet too


def _empty() -> np.ndarray:
    return np.zeros((VIEW, VIEW), np.float32)


def decibels(rain: np.ndarray) -> np.ndarray:
    """Return the strength of the echo, in dBZ (Marshall-Palmer)."""
    return 23.0 + 16.0 * np.log10(np.maximum(rain, 1e-3))


def nearby(values: np.ndarray, reach: int) -> np.ndarray:
    """Add up the values in the square around each pixel."""
    total = np.pad(values.astype(float), ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    height, width = values.shape
    top = np.clip(np.arange(height) - reach, 0, height)[:, None]
    bottom = np.clip(np.arange(height) + reach + 1, 0, height)[:, None]
    left = np.clip(np.arange(width) - reach, 0, width)[None, :]
    right = np.clip(np.arange(width) + reach + 1, 0, width)[None, :]
    return (
        total[bottom, right]
        - total[top, right]
        - total[bottom, left]
        + total[top, left]
    )


@dataclass
class Echoes:
    """How often, and how strongly, each pixel around a location echoes."""

    frames: int = 0
    share: np.ndarray = field(default_factory=_empty)
    strength: np.ndarray = field(default_factory=_empty)  # dBZ
    learned: datetime | None = None

    def learn(self, time: datetime, rain: np.ndarray) -> bool:
        """Take in a frame, once, when it has hardly any rain."""
        if self.learned is not None and time <= self.learned:
            return False
        self.learned = time
        echo = rain >= ECHO
        if (echo & ~self._usual()).mean() > QUIET:
            return False
        weight = max(1 / (self.frames + 1), 1 / MEMORY)
        self.share = self.share + (echo - self.share) * np.float32(weight)
        # The strength is the average of the frames with an echo
        part = np.where(echo, weight / np.maximum(self.share, weight), 0)
        self.strength = (
            self.strength + (decibels(rain) - self.strength) * np.minimum(part, 1)
        ).astype(np.float32)
        self.frames += 1
        return True

    def _usual(self) -> np.ndarray:
        """Mark the places that often echo."""
        if self.frames < MIN_FRAMES:
            return np.zeros_like(self.share, bool)
        often = self.share >= OFTEN
        return often | (with_neighbours(often) & (self.share >= SOMETIMES))

    def find(self, rain: np.ndarray, minimum: float) -> np.ndarray:
        """Mark what looks like rain, but is the usual echo of that place."""
        usual = self._usual()
        if not usual.any():
            return usual
        wet = rain >= minimum
        same = wet & usual & (decibels(rain) <= self.strength + STRONGER_DB)
        others = ~with_neighbours(usual)
        around = nearby(wet & others, AROUND) / np.maximum(nearby(others, AROUND), 1)
        return same & (around < RAIN_AROUND)

    def as_dict(self) -> dict[str, Any]:
        """Return this in a form that can be stored."""
        return {
            "frames": self.frames,
            "share": _pack(self.share * 255),
            "strength": _pack(self.strength + 64),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Echoes":
        """Return what was stored."""
        return cls(
            int(data["frames"]),
            _unpack(data["share"]) / 255,
            _unpack(data["strength"]) - 64,
        )


def _pack(values: np.ndarray) -> str:
    small = np.clip(np.round(values), 0, 255).astype(np.uint8)
    return base64.b64encode(zlib.compress(small.tobytes())).decode()


def _unpack(text: str) -> np.ndarray:
    small = np.frombuffer(zlib.decompress(base64.b64decode(text)), np.uint8)
    return small.reshape(VIEW, VIEW).astype(np.float32)
