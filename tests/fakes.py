"""Test doubles shared by several test files (not a test file itself)."""

import httplib2
from googleapiclient.errors import HttpError

from tellio.adapters.ffmpeg import ffmpeg


def http_error(status, reason=b"backendError"):
    return HttpError(httplib2.Response({"status": status}), b'{"error": {"errors": [{"reason": "' + reason + b'"}]}}')


class Request:
    def __init__(self, yt, name, kwargs):
        self.yt, self.name, self.kwargs = yt, name, kwargs
        self.chunks = 0

    def execute(self):
        self.yt.calls.append((self.name, self.kwargs))
        reply = self.yt.replies.get(self.name, {})
        if isinstance(reply, list):  # one reply per call, in order
            reply = reply.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply(self.kwargs) if callable(reply) else reply

    def next_chunk(self):
        self.chunks += 1
        if self.chunks == 1:
            return type("Progress", (), {"progress": lambda self: 0.5})(), None
        return None, self.execute()


class FakeYouTube:
    """yt.<resource>().<method>(**kwargs) gives a request; execute() records the call and returns replies[name]."""

    def __init__(self, **replies):
        self.calls = []
        self.replies = {"videos.insert": {"id": "vid1"}, "playlistItems.list": {"items": []},
                        "playlists.list": {"items": []}, "captions.list": {"items": []},
                        "channels.list": {"items": [{"status": {"longUploadsStatus": "allowed"}}]}}
        self.replies.update({k.replace("_", "."): v for k, v in replies.items()})

    def __getattr__(self, resource):
        if resource.startswith("_"):
            raise AttributeError(resource)
        yt = self

        class Resource:
            def __getattr__(self, method):
                return lambda **kwargs: Request(yt, f"{resource}.{method}", kwargs)
        return lambda: Resource()

    def names(self):
        return [name for name, _ in self.calls]


def make_mp4(path, seconds=2):
    path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg("-f", "lavfi", "-i", f"color=c=black:s=64x64:r=1:d={seconds}", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
           "-t", str(seconds), "-c:v", "libx264", "-c:a", "aac", "-shortest", str(path))
    return path
