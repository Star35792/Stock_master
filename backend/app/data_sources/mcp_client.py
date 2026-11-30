"""MCP（Model Context Protocol）Streamable HTTP 客户端与 OAuth 2.1 授权辅助。

设计约束：

- 只依赖标准库。本项目出站 HTTP 一律使用 ``urllib``，不为单一数据源引入
  ``httpx`` / ``mcp`` SDK 之类的运行时依赖。
- 本模块只负责**传输与授权**，不理解任何业务语义；归一化落在各数据源适配器里。
- 令牌写在调用方指定的路径（默认 ``data/`` 下，已被 ``.gitignore`` 覆盖），
  文件权限尽量收紧到属主可读写。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

MCP_PROTOCOL_VERSION = "2025-06-18"
DEFAULT_USER_AGENT = "stock-master/1.0 (+local)"


# --------------------------------------------------------------------------- #
# 异常
# --------------------------------------------------------------------------- #


class McpError(RuntimeError):
    """MCP 相关错误的基类。"""


class McpTransportError(McpError):
    """网络、协议或响应格式层面的失败。"""


class McpAuthError(McpError):
    """授权缺失、失效或刷新失败。"""


class McpToolError(McpError):
    """工具调用返回 ``isError=true``。"""

    def __init__(self, message: str, *, code: Any = None, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


# --------------------------------------------------------------------------- #
# 令牌
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class OAuthTokenSet:
    access_token: str
    expires_at: float
    refresh_token: str | None = None
    token_type: str = "Bearer"
    scope: str | None = None
    resource: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    redirect_uri: str | None = None
    obtained_at: str | None = None

    @property
    def expired(self, *, skew_seconds: int = 90) -> bool:
        return time.time() >= (self.expires_at - skew_seconds)

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "token_type": self.token_type,
            "scope": self.scope,
            "expires_at": self.expires_at,
            "resource": self.resource,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "redirect_uri": self.redirect_uri,
            "obtained_at": self.obtained_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> OAuthTokenSet:
        return cls(
            access_token=payload["access_token"],
            expires_at=float(payload.get("expires_at") or 0),
            refresh_token=payload.get("refresh_token"),
            token_type=payload.get("token_type") or "Bearer",
            scope=payload.get("scope"),
            resource=payload.get("resource"),
            client_id=payload.get("client_id"),
            client_secret=payload.get("client_secret"),
            redirect_uri=payload.get("redirect_uri"),
            obtained_at=payload.get("obtained_at"),
        )


class OAuthTokenStore:
    """把令牌落在本地 JSON 文件里；不落库，避免和业务事务耦合。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> OAuthTokenSet | None:
        if not self.path.exists():
            return None
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:  # pragma: no cover - 损坏文件走重新授权
            raise McpAuthError(f"令牌文件无法解析：{self.path}：{exc}") from exc
        if not isinstance(payload, dict) or not payload.get("access_token"):
            return None
        return OAuthTokenSet.from_dict(payload)

    def save(self, tokens: OAuthTokenSet) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".part")
        tmp.write_text(json.dumps(tokens.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:  # pragma: no cover - Windows 上部分文件系统不支持
            pass
        tmp.replace(self.path)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# HTTP 基础
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8") or "null")
        except ValueError as exc:
            raise McpTransportError(
                f"响应不是合法 JSON（HTTP {self.status}）：{self.body[:300]!r}"
            ) from exc


def _headers_of(message: Any) -> dict[str, str]:
    return {k.lower(): v for k, v in message.headers.items()}


def http_request(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
    max_bytes: int = 8 * 1024 * 1024,
) -> HttpResponse:
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("User-Agent", DEFAULT_USER_AGENT)
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            body = response.read(max_bytes)
            return HttpResponse(response.status, _headers_of(response), body)
    except urllib.error.HTTPError as exc:
        body = exc.read(max_bytes) if exc.fp else b""
        return HttpResponse(exc.code, _headers_of(exc), body)
    except (TimeoutError, urllib.error.URLError) as exc:
        raise McpTransportError(f"请求失败：{url}：{exc}") from exc


def _post_form(url: str, fields: dict[str, str], *, timeout: float = 30) -> HttpResponse:
    body = urllib.parse.urlencode(fields).encode("utf-8")
    return http_request(
        url,
        method="POST",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=timeout,
    )


def _post_json(
    url: str,
    payload: Any,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 30,
) -> HttpResponse:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    merged = {"Content-Type": "application/json"}
    merged.update(headers or {})
    return http_request(url, method="POST", data=body, headers=merged, timeout=timeout)


# --------------------------------------------------------------------------- #
# OAuth 2.1
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class OAuthMetadata:
    issuer: str | None
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None
    revocation_endpoint: str | None
    resource: str | None
    scopes_supported: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> OAuthMetadata:
        authorization_endpoint = payload.get("authorization_endpoint")
        token_endpoint = payload.get("token_endpoint")
        if not authorization_endpoint or not token_endpoint:
            raise McpAuthError("授权服务器元数据缺少 authorization_endpoint / token_endpoint")
        return cls(
            issuer=payload.get("issuer"),
            authorization_endpoint=str(authorization_endpoint),
            token_endpoint=str(token_endpoint),
            registration_endpoint=payload.get("registration_endpoint"),
            revocation_endpoint=payload.get("revocation_endpoint"),
            resource=payload.get("resource"),
            scopes_supported=tuple(payload.get("scopes_supported") or ()),
        )


def _origin(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def discover_oauth_metadata(mcp_url: str, *, timeout: float = 20) -> OAuthMetadata:
    """按 RFC 9728 + RFC 8414 逐级发现授权服务器元数据。"""

    origin = _origin(mcp_url)
    resource_candidates = (
        f"{origin}/.well-known/oauth-protected-resource",
        f"{mcp_url.rstrip('/')}/.well-known/oauth-protected-resource",
    )
    authorization_servers: list[str] = []
    resource_name: str | None = None
    for candidate in resource_candidates:
        response = http_request(candidate, timeout=timeout)
        if response.status != 200:
            continue
        payload = response.json()
        if isinstance(payload, dict):
            authorization_servers = [
                str(item) for item in payload.get("authorization_servers") or []
            ]
            resource_name = payload.get("resource")
            if authorization_servers:
                break
    if not authorization_servers:
        authorization_servers = [f"{origin}/"]

    last_error: Exception | None = None
    for server in authorization_servers:
        base = server.rstrip("/")
        for candidate in (
            f"{base}/.well-known/oauth-authorization-server",
            f"{base}/.well-known/openid-configuration",
        ):
            response = http_request(candidate, timeout=timeout)
            if response.status != 200:
                continue
            try:
                metadata = OAuthMetadata.from_dict(response.json())
            except (McpAuthError, ValueError) as exc:
                last_error = exc
                continue
            return replace(metadata, resource=metadata.resource or resource_name)
    raise McpAuthError(
        f"未发现可用的授权服务器元数据（尝试：{authorization_servers}）"
    ) from last_error


def register_client(
    metadata: OAuthMetadata,
    *,
    redirect_uri: str,
    client_name: str = "stock-master",
    registration_scope: str | None = None,
    timeout: float = 20,
) -> tuple[str, str | None]:
    """RFC 7591 动态客户端注册；返回 ``(client_id, client_secret)``。

    注意：同花顺的注册端点不认 ``scope`` 字段（带上会直接 400 ``invalid_scope``），
    scope 只在授权请求里声明，因此这里默认不发送。
    """

    if not metadata.registration_endpoint:
        raise McpAuthError("授权服务器未提供 register_client 端点，无法动态注册")
    payload = {
        "client_name": client_name,
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "client_secret_post",
    }
    if registration_scope:
        payload["scope"] = registration_scope
    response = _post_json(metadata.registration_endpoint, payload, timeout=timeout)
    if response.status not in (200, 201):
        raise McpAuthError(f"动态客户端注册失败（HTTP {response.status}）：{response.body[:300]!r}")
    body = response.json()
    client_id = body.get("client_id")
    if not client_id:
        raise McpAuthError("动态客户端注册响应缺少 client_id")
    return str(client_id), body.get("client_secret")


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def build_authorization_url(
    metadata: OAuthMetadata,
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    scope: str | None = None,
    resource: str | None = None,
) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if scope:
        params["scope"] = scope
    target_resource = resource or metadata.resource
    if target_resource:
        params["resource"] = target_resource
    separator = "&" if urllib.parse.urlsplit(metadata.authorization_endpoint).query else "?"
    return f"{metadata.authorization_endpoint}{separator}{urllib.parse.urlencode(params)}"


def _tokens_from_payload(
    payload: dict[str, Any], *, previous: OAuthTokenSet | None = None
) -> OAuthTokenSet:
    access_token = payload.get("access_token")
    if not access_token:
        raise McpAuthError(f"令牌响应缺少 access_token：{payload}")
    expires_in = payload.get("expires_in")
    if expires_in is None:
        # 没有显式有效期时按 55 分钟保守估计，避免把长期令牌当成永不过期。
        lifetime = 3300.0
    else:
        lifetime = float(expires_in)
    base = previous
    return OAuthTokenSet(
        access_token=str(access_token),
        expires_at=time.time() + lifetime,
        refresh_token=payload.get("refresh_token") or (base.refresh_token if base else None),
        token_type=payload.get("token_type") or (base.token_type if base else "Bearer"),
        scope=payload.get("scope") or (base.scope if base else None),
        resource=base.resource if base else None,
        client_id=base.client_id if base else None,
        client_secret=base.client_secret if base else None,
        redirect_uri=base.redirect_uri if base else None,
        obtained_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    )


def exchange_code(
    metadata: OAuthMetadata,
    *,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    client_id: str,
    client_secret: str | None,
    resource: str | None = None,
    timeout: float = 30,
) -> OAuthTokenSet:
    fields = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": code_verifier,
    }
    if client_secret:
        fields["client_secret"] = client_secret
    target_resource = resource or metadata.resource
    if target_resource:
        fields["resource"] = target_resource
    response = _post_form(metadata.token_endpoint, fields, timeout=timeout)
    if response.status != 200:
        raise McpAuthError(f"换取访问令牌失败（HTTP {response.status}）：{response.body[:300]!r}")
    tokens = _tokens_from_payload(
        response.json(),
        previous=OAuthTokenSet(
            access_token="",
            expires_at=0,
            resource=target_resource,
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
        ),
    )
    return tokens


def refresh_access_token(
    metadata: OAuthMetadata,
    tokens: OAuthTokenSet,
    *,
    timeout: float = 30,
) -> OAuthTokenSet:
    if not tokens.refresh_token:
        raise McpAuthError("令牌已过期且没有 refresh_token，需要重新授权")
    if not tokens.client_id:
        raise McpAuthError("令牌缺少 client_id，无法刷新，需要重新授权")
    fields = {
        "grant_type": "refresh_token",
        "refresh_token": tokens.refresh_token,
        "client_id": tokens.client_id,
    }
    if tokens.client_secret:
        fields["client_secret"] = tokens.client_secret
    if tokens.resource:
        fields["resource"] = tokens.resource
    response = _post_form(metadata.token_endpoint, fields, timeout=timeout)
    if response.status != 200:
        raise McpAuthError(f"刷新访问令牌失败（HTTP {response.status}）：{response.body[:300]!r}")
    refreshed = _tokens_from_payload(response.json(), previous=tokens)
    return replace(refreshed, resource=tokens.resource, client_id=tokens.client_id,
                   client_secret=tokens.client_secret, redirect_uri=tokens.redirect_uri)


# --------------------------------------------------------------------------- #
# 本地回调服务
# --------------------------------------------------------------------------- #


class LocalCallbackServer:
    """在 127.0.0.1 上收一次 OAuth 回调；只用于一次性交互授权。"""

    def __init__(self, host: str = "127.0.0.1", port: int = 0, path: str = "/callback") -> None:
        self.host = host
        self.path = path
        self.result: dict[str, str] = {}
        self._server = HTTPServer((host, port), self._build_handler())
        self.redirect_uri = f"http://{host}:{self._server.server_port}{path}"

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - stdlib 命名
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path != outer.path:
                    self.send_response(404)
                    self.end_headers()
                    return
                query = urllib.parse.parse_qs(parsed.query)
                for key in ("code", "state", "error", "error_description"):
                    if key in query:
                        outer.result[key] = query[key][0]
                body = (
                    "<html><meta charset='utf-8'><body style='font-family:system-ui;padding:40px'>"
                    "<h2>授权已返回</h2><p>可以关闭此页面，回到终端继续。</p></body></html>"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:  # 不污染脚本输出
                return

        return Handler

    def serve_once(
        self, *, expected_state: str, timeout: float, open_url: str | None = None
    ) -> str:
        import threading

        error: list[BaseException] = []

        def worker() -> None:
            try:
                self._server.handle_request()
            except BaseException as exc:  # pragma: no cover - 端口被抢占等
                error.append(exc)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        if open_url:
            try:
                webbrowser.open(open_url)
            except Exception:  # pragma: no cover - 无桌面环境时由调用方打印链接
                pass
        deadline = time.time() + timeout
        while thread.is_alive() and time.time() < deadline:
            thread.join(0.2)
        if thread.is_alive():
            raise McpAuthError("等待浏览器授权超时；请重新执行并在限定时间内完成授权")
        if error:
            raise McpAuthError(f"本地回调服务异常：{error[0]}") from error[0]
        if "error" in self.result:
            detail = self.result.get("error_description") or self.result["error"]
            raise McpAuthError(f"授权被拒绝或失败：{detail}")
        state = self.result.get("state")
        if state != expected_state:
            raise McpAuthError("回调 state 不匹配，疑似跨站请求伪造，已中止")
        code = self.result.get("code")
        if not code:
            raise McpAuthError("回调未携带授权码")
        return code

    def close(self) -> None:
        try:
            self._server.server_close()
        except OSError:  # pragma: no cover
            pass


def run_authorization_code_flow(
    mcp_url: str,
    *,
    scope: str = "tools.read",
    client_name: str = "stock-master",
    timeout: float = 300,
    on_status: Any = None,
) -> tuple[OAuthTokenSet, OAuthMetadata]:
    """完整走一次交互授权：发现 → 注册 → PKCE → 浏览器 → 换令牌。"""

    def notify(message: str) -> None:
        if on_status is not None:
            on_status(message)

    metadata = discover_oauth_metadata(mcp_url)
    notify(f"授权服务器：{metadata.issuer or metadata.token_endpoint}")

    server = LocalCallbackServer()
    try:
        client_id, client_secret = register_client(
            metadata, redirect_uri=server.redirect_uri, client_name=client_name
        )
        notify(f"已注册客户端 {client_id}，回调地址 {server.redirect_uri}")
        verifier, challenge = _pkce_pair()
        state = secrets.token_urlsafe(16)
        url = build_authorization_url(
            metadata,
            client_id=client_id,
            redirect_uri=server.redirect_uri,
            state=state,
            code_challenge=challenge,
            scope=scope,
        )
        notify(f"请在浏览器完成授权：{url}")
        code = server.serve_once(expected_state=state, timeout=timeout, open_url=url)
        tokens = exchange_code(
            metadata,
            code=code,
            redirect_uri=server.redirect_uri,
            code_verifier=verifier,
            client_id=client_id,
            client_secret=client_secret,
        )
        return tokens, metadata
    finally:
        server.close()


# --------------------------------------------------------------------------- #
# MCP Streamable HTTP 客户端
# --------------------------------------------------------------------------- #


def _parse_sse_message(raw: bytes) -> Any | None:
    """把单个 SSE 事件解析成 JSON-RPC 消息；非 JSON 或 keep-alive 返回 None。"""

    data_lines: list[str] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if not data_lines:
        return None
    payload = "\n".join(data_lines)
    if not payload.strip():
        return None
    try:
        return json.loads(payload)
    except ValueError:
        return None


class StreamableHttpMcpClient:
    """最小可用的 MCP Streamable HTTP 客户端（JSON-RPC 2.0）。

    只实现本项目需要的三件事：``initialize``、``tools/list``、``tools/call``。
    """

    def __init__(
        self,
        url: str,
        *,
        token_store: OAuthTokenStore | None = None,
        timeout: float = 60,
        client_name: str = "stock-master",
        metadata: OAuthMetadata | None = None,
    ) -> None:
        self.url = url
        self.token_store = token_store
        self.timeout = timeout
        self.client_name = client_name
        self._metadata = metadata
        self._tokens: OAuthTokenSet | None = None
        self._session_id: str | None = None
        self._protocol_version: str | None = None
        self._request_id = 0
        self._initialized = False

    # -- 令牌 -------------------------------------------------------------- #

    @property
    def metadata(self) -> OAuthMetadata:
        if self._metadata is None:
            self._metadata = discover_oauth_metadata(self.url)
        return self._metadata

    def _load_tokens(self) -> OAuthTokenSet:
        if self._tokens is not None:
            return self._tokens
        if self.token_store is None:
            raise McpAuthError("未配置令牌存储")
        tokens = self.token_store.load()
        if tokens is None:
            raise McpAuthError("本地没有授权令牌，需要先执行一次授权流程")
        self._tokens = tokens
        return tokens

    def _authorization_header(self) -> str:
        tokens = self._load_tokens()
        if tokens.expired:
            if not tokens.refresh_token:
                raise McpAuthError("访问令牌已过期，且没有 refresh_token，需要重新授权")
            tokens = refresh_access_token(self.metadata, tokens)
            if self.token_store is not None:
                self.token_store.save(tokens)
            self._tokens = tokens
        return f"{tokens.token_type} {tokens.access_token}"

    def force_refresh(self) -> None:
        tokens = self._load_tokens()
        refreshed = refresh_access_token(self.metadata, tokens)
        if self.token_store is not None:
            self.token_store.save(refreshed)
        self._tokens = refreshed

    # -- 传输 -------------------------------------------------------------- #

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": self._authorization_header(),
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._protocol_version:
            headers["MCP-Protocol-Version"] = self._protocol_version
        return headers

    def _send(self, message: dict[str, Any], *, retry_on_401: bool = True) -> Any:
        response = _post_json(
            self.url, message, headers=self._headers(), timeout=self.timeout
        )
        if response.status == 401 and retry_on_401:
            self.force_refresh()
            return self._send(message, retry_on_401=False)
        if response.status == 202:
            return None
        if response.status >= 400:
            raise McpTransportError(
                f"MCP 请求失败（HTTP {response.status}）：{response.body[:400]!r}"
            )
        session_id = response.headers.get("mcp-session-id")
        if session_id:
            self._session_id = session_id
        content_type = (response.headers.get("content-type") or "").lower()
        if "text/event-stream" in content_type:
            return _parse_sse_message(response.body)
        if not response.body.strip():
            return None
        payload = response.json()
        if isinstance(payload, dict) and payload.get("error"):
            error = payload["error"]
            raise McpTransportError(f"MCP 返回错误：{error}")
        return payload

    def _request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        message = {"jsonrpc": "2.0", "id": self._next_id(), "method": method}
        if params is not None:
            message["params"] = params
        payload = self._send(message)
        if payload is None:
            raise McpTransportError(f"{method} 未返回响应")
        if isinstance(payload, dict) and "result" in payload:
            return payload["result"]
        if isinstance(payload, dict) and payload.get("error"):
            raise McpTransportError(f"{method} 返回错误：{payload['error']}")
        raise McpTransportError(f"{method} 响应格式不符合 JSON-RPC：{payload!r}")

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    # -- 协议 -------------------------------------------------------------- #

    def initialize(self) -> dict[str, Any]:
        if self._initialized:
            return {"protocolVersion": self._protocol_version}
        result = self._request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": self.client_name, "version": "1.0.0"},
            },
        )
        if isinstance(result, dict):
            self._protocol_version = str(result.get("protocolVersion") or MCP_PROTOCOL_VERSION)
        self._notify("notifications/initialized")
        self._initialized = True
        return result if isinstance(result, dict) else {}

    def list_tools(self) -> list[dict[str, Any]]:
        self.initialize()
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params = {"cursor": cursor} if cursor else {}
            result = self._request("tools/list", params)
            page = (result or {}).get("tools") or []
            tools.extend(page)
            cursor = (result or {}).get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None, *, timeout: float | None = None
    ) -> dict[str, Any]:
        self.initialize()
        previous_timeout = self.timeout
        if timeout is not None:
            self.timeout = timeout
        try:
            result = self._request("tools/call", {"name": name, "arguments": arguments or {}})
        finally:
            self.timeout = previous_timeout
        if not isinstance(result, dict):
            raise McpTransportError(f"tools/call 响应格式异常：{result!r}")
        return result

    def call_tool_json(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        """调用工具并把内容块还原成 Python 对象。"""

        result = self.call_tool(name, arguments)
        content = result.get("content") or []
        texts = [
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        joined = "\n".join(texts).strip()
        if result.get("isError"):
            raise McpToolError(joined or f"工具 {name} 调用失败", data=result)
        if not joined:
            return result.get("structuredContent")
        if result.get("structuredContent") is not None and not joined.startswith(("{", "[")):
            return result["structuredContent"]
        try:
            return json.loads(joined)
        except ValueError:
            return joined
