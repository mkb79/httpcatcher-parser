"""Decode HTTP Catcher frames or read a session grouped by connection and request."""

from .frames import DecodeError, Frame, FrameType, iter_frames
from .session import Session, read_session

__all__ = ["DecodeError", "Frame", "FrameType", "Session", "iter_frames", "read_session"]
