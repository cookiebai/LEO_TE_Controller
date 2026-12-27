"""Minimal Redis RESP client using only the Python standard library.

The queue database used by the integration image is plain Redis on TCP/6380.
This module intentionally implements only the small command subset needed by
throughput evidence collection; it does not require redis-py.
"""

import json
import socket
from urllib.parse import unquote, urlparse

from .redis_source import redis_source, tcp_connect


class RedisError(RuntimeError):
    pass


def _encode_command(*parts):
    encoded = [str(part).encode("utf-8") for part in parts]
    out = [b"*" + str(len(encoded)).encode("ascii") + b"\r\n"]
    for part in encoded:
        out.append(b"$" + str(len(part)).encode("ascii") + b"\r\n")
        out.append(part + b"\r\n")
    return b"".join(out)


class RedisConnection:
    def __init__(self, url, timeout=5.0):
        parsed = urlparse(url)
        if parsed.scheme not in ("redis", "tcp"):
            raise ValueError("Redis URL must use redis://host:6380/db syntax")
        if not parsed.hostname:
            raise ValueError("Redis URL has no host")
        self.host = parsed.hostname
        self.port = parsed.port or 6379
        self.username = unquote(parsed.username) if parsed.username else None
        self.password = unquote(parsed.password) if parsed.password else None
        try:
            self.database = int(parsed.path.lstrip("/") or 0)
        except ValueError as exc:
            raise ValueError("Redis URL database must be an integer") from exc
        self.timeout = timeout
        self.socket = tcp_connect(
            self.host, self.port, timeout=timeout, source_address=redis_source(self.host)
        )
        self.socket.settimeout(timeout)
        self.reader = self.socket.makefile("rb")
        if self.password is not None:
            if self.username:
                self.execute("AUTH", self.username, self.password)
            else:
                self.execute("AUTH", self.password)
        if self.database:
            self.execute("SELECT", self.database)

    def close(self):
        try:
            self.reader.close()
        finally:
            self.socket.close()

    def _read_line(self):
        line = self.reader.readline()
        if not line:
            raise RedisError("Redis connection closed")
        if not line.endswith(b"\r\n"):
            raise RedisError("Malformed Redis response line")
        return line[:-2]

    def _read_response(self):
        line = self._read_line()
        if not line:
            raise RedisError("Empty Redis response")
        prefix, payload = line[:1], line[1:]
        if prefix == b"+":
            return payload.decode("utf-8")
        if prefix == b"-":
            raise RedisError(payload.decode("utf-8", "replace"))
        if prefix == b":":
            return int(payload)
        if prefix == b"$":
            length = int(payload)
            if length == -1:
                return None
            data = self.reader.read(length)
            ending = self.reader.read(2)
            if len(data) != length or ending != b"\r\n":
                raise RedisError("Malformed Redis bulk response")
            return data.decode("utf-8")
        if prefix == b"*":
            length = int(payload)
            if length == -1:
                return None
            return [self._read_response() for _ in range(length)]
        raise RedisError(f"Unknown Redis response prefix {prefix!r}")

    def execute(self, *parts):
        try:
            self.socket.sendall(_encode_command(*parts))
            return self._read_response()
        except socket.timeout as exc:
            raise RedisError("Redis operation timed out") from exc

    def rpush(self, key, value):
        return self.execute("RPUSH", key, value)

    def set(self, key, value):
        return self.execute("SET", key, value)

    def ltrim(self, key, start, stop):
        return self.execute("LTRIM", key, start, stop)

    def lrange(self, key, start=0, stop=-1):
        return self.execute("LRANGE", key, start, stop) or []


def canonical_json(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def write_json(url, key, payload, mode="rpush", maxlen=10000, timeout=5.0):
    if maxlen is not None and maxlen < 1:
        raise ValueError("maxlen must be positive")
    body = canonical_json(payload)
    connection = RedisConnection(url, timeout=timeout)
    try:
        if mode == "set":
            connection.set(key, body)
        elif mode == "rpush":
            connection.rpush(key, body)
            if maxlen:
                connection.ltrim(key, -int(maxlen), -1)
        else:
            raise ValueError("mode must be rpush or set")
    finally:
        connection.close()
    return {"key": key, "mode": mode, "bytes": len(body.encode("utf-8"))}


def read_json_list(url, key, timeout=5.0):
    connection = RedisConnection(url, timeout=timeout)
    try:
        values = connection.lrange(key, 0, -1)
    finally:
        connection.close()
    result = []
    for index, value in enumerate(values):
        try:
            result.append(json.loads(value))
        except ValueError as exc:
            raise RedisError(f"Redis list entry {index} is not valid JSON") from exc
    return result


def safe_redis_url(url):
    parsed = urlparse(url)
    if not parsed.hostname:
        return "redis://<invalid>"
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = "[" + host + "]"
    port = f":{parsed.port}" if parsed.port else ""
    userinfo = "***@" if parsed.username or parsed.password else ""
    path = parsed.path or ""
    return f"redis://{userinfo}{host}{port}{path}"
