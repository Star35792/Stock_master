"""同花顺投资账本 MCP：一次性交互授权与工具面探查。

用法（工作目录 ``backend/``）::

    uv run --extra dev python -m scripts.ingest.ths_ledger_auth
    uv run --extra dev python -m scripts.ingest.ths_ledger_auth --call account_list
    uv run --extra dev python -m scripts.ingest.ths_ledger_auth --reauth

第一次运行会注册动态客户端并打开浏览器完成 OAuth 授权，令牌落在
``data/ths_ledger_token.json``（已被 ``.gitignore`` 覆盖）。之后刷新令牌由
``StreamableHttpMcpClient`` 自动处理，不需要重复授权。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from app.data_sources.mcp_client import (
    McpAuthError,
    McpError,
    OAuthTokenStore,
    StreamableHttpMcpClient,
    run_authorization_code_flow,
)

DEFAULT_URL = "https://tzzb.10jqka.com.cn/mcp"
DEFAULT_TOKEN_PATH = Path("data/ths_ledger_token.json")


def _print(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _summarize_tools(tools: list[dict[str, Any]]) -> None:
    print(json.dumps({"tool_count": len(tools)}, ensure_ascii=False))
    for tool in tools:
        schema = tool.get("inputSchema") or {}
        properties = schema.get("properties") or {}
        required = schema.get("required") or []
        params = []
        for name, spec in properties.items():
            kind = (spec or {}).get("type", "?")
            marker = "*" if name in required else ""
            params.append(f"{name}{marker}:{kind}")
        description = (tool.get("description") or "").strip().splitlines()
        print(
            json.dumps(
                {
                    "name": tool.get("name"),
                    "description": description[0] if description else "",
                    "params": params,
                },
                ensure_ascii=False,
            )
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="同花顺投资账本 MCP 授权与探查")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--token-path", type=Path, default=DEFAULT_TOKEN_PATH)
    parser.add_argument("--reauth", action="store_true", help="忽略已有令牌，重新授权")
    parser.add_argument("--authorize-only", action="store_true")
    parser.add_argument("--list-tools", action="store_true", help="打印工具清单并退出")
    parser.add_argument("--call", help="调用某个工具并打印原始结果")
    parser.add_argument("--args", default="{}", help="工具参数 JSON")
    parser.add_argument("--dump-schema", type=Path, help="把完整 tools/list 响应写到指定文件")
    args = parser.parse_args()

    store = OAuthTokenStore(args.token_path)
    if args.reauth:
        store.clear()

    if store.load() is None:
        _print(f"未找到令牌，开始授权：{args.url}")
        try:
            tokens, metadata = run_authorization_code_flow(
                args.url, scope="tools.read", on_status=_print
            )
        except McpError as exc:
            _print(f"授权失败：{exc}")
            return 2
        tokens = tokens.__class__(
            access_token=tokens.access_token,
            expires_at=tokens.expires_at,
            refresh_token=tokens.refresh_token,
            token_type=tokens.token_type,
            scope=tokens.scope,
            resource=tokens.resource,
            client_id=tokens.client_id,
            client_secret=tokens.client_secret,
            redirect_uri=tokens.redirect_uri,
            obtained_at=tokens.obtained_at,
        )
        store.save(tokens)
        _print(f"令牌已保存到 {args.token_path}（有效期至 {tokens.expires_at:.0f}）")
        _print(json.dumps({"metadata": metadata.__dict__}, ensure_ascii=False))
    else:
        _print(f"复用已有令牌：{args.token_path}")

    if args.authorize_only:
        return 0

    client = StreamableHttpMcpClient(args.url, token_store=store, timeout=90)
    try:
        info = client.initialize()
        _print(json.dumps({"server": info}, ensure_ascii=False))
        if args.call:
            payload = client.call_tool_json(args.call, json.loads(args.args))
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        tools = client.list_tools()
        if args.dump_schema:
            args.dump_schema.parent.mkdir(parents=True, exist_ok=True)
            args.dump_schema.write_text(
                json.dumps(tools, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            _print(f"完整工具定义已写入 {args.dump_schema}")
        _summarize_tools(tools)
    except McpAuthError as exc:
        _print(f"授权失效：{exc}；请加 --reauth 重新授权")
        return 3
    except McpError as exc:
        _print(f"调用失败：{exc}")
        return 4
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
