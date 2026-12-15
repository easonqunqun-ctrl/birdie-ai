"""W8-T3：QUOTA_MODE=unlimited 模式行为测试。

验证当 settings.QUOTA_MODE 切到 `unlimited` 时：
  1. 新建免费用户的分析 / 对话配额记录 total = -1
  2. /users/me 返回 analysis_remaining / chat_remaining_today / *_total 都 = -1
  3. 既有 strict 配额在 unlimited 下对外显示 -1，切回 strict 后仍保留原额度
  4. 切回 strict 后新用户回到 3 / 5 默认值
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import AsyncClient

from app.config import settings


@pytest_asyncio.fixture
async def quota_unlimited(monkeypatch: pytest.MonkeyPatch) -> None:
    """打开 QUOTA_MODE=unlimited（仅本测试生效，自动还原）."""
    monkeypatch.setattr(settings, "QUOTA_MODE", "unlimited")


@pytest.mark.asyncio
async def test_unlimited_mode_new_user_gets_minus_one_quota(
    client: AsyncClient,
    auth_headers: dict[str, str],
    quota_unlimited: None,
):
    """unlimited 模式下，新用户首次拉 /me 应得到 -1 配额（前端 < 0 即无限）."""
    resp = await client.get("/v1/users/me", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    quota = resp.json()["data"]["quota"]
    assert quota["analysis_remaining"] == -1
    assert quota["analysis_total"] == -1
    assert quota["chat_remaining_today"] == -1
    assert quota["chat_total_today"] == -1


@pytest.mark.asyncio
async def test_unlimited_mode_consume_does_not_block(
    client: AsyncClient,
    auth_headers: dict[str, str],
    quota_unlimited: None,
):
    """unlimited 模式下连发多次分析也不会被卡（remaining 永远是 -1）."""
    # 拉一次 /me 触发配额初始化
    await client.get("/v1/users/me", headers=auth_headers)

    # 连续 5 次（远超 strict 模式下的 3 次月限）申请上传凭证，应全部 200
    for _ in range(5):
        resp = await client.post(
            "/v1/analyses/upload-token",
            headers=auth_headers,
            json={
                "file_name": "swing.mp4",
                "file_size": 1024 * 1024,
                "file_type": "video/mp4",
                "duration": 8.0,
            },
        )
        assert resp.status_code == 200, resp.text

    # 拉 /me 再确认 remaining 仍为 -1
    me = (await client.get("/v1/users/me", headers=auth_headers)).json()["data"]
    assert me["quota"]["analysis_remaining"] == -1


@pytest.mark.asyncio
async def test_strict_mode_default_still_returns_3_5(
    client: AsyncClient,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
):
    """对照组：strict 模式下，新免费用户拿到 3 / 5（不因本地 .env QUOTA_MODE=unlimited 而误伤）."""
    monkeypatch.setattr(settings, "QUOTA_MODE", "strict")
    resp = await client.get("/v1/users/me", headers=auth_headers)
    quota = resp.json()["data"]["quota"]
    assert quota["analysis_remaining"] == 3
    assert quota["analysis_total"] == 3
    assert quota["chat_remaining_today"] == 5
    assert quota["chat_total_today"] == 5


@pytest.mark.asyncio
async def test_unlimited_does_not_overwrite_existing_strict_quota(
    client: AsyncClient,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
):
    """全局不限次即时生效，切回 strict 后仍能读到原月度和日度配额。"""
    monkeypatch.setattr(settings, "QUOTA_MODE", "strict")
    # strict 模式：先初始化记录
    me1 = (await client.get("/v1/users/me", headers=auth_headers)).json()["data"]
    assert me1["quota"]["analysis_remaining"] == 3

    # 切 unlimited
    monkeypatch.setattr(settings, "QUOTA_MODE", "unlimited")
    me2 = (await client.get("/v1/users/me", headers=auth_headers)).json()["data"]
    assert me2["quota"]["analysis_remaining"] == -1
    assert me2["quota"]["chat_remaining_today"] == -1

    monkeypatch.setattr(settings, "QUOTA_MODE", "strict")
    me3 = (await client.get("/v1/users/me", headers=auth_headers)).json()["data"]
    assert me3["quota"]["analysis_remaining"] == 3
    assert me3["quota"]["chat_remaining_today"] == 5


@pytest.mark.asyncio
async def test_concurrent_me_does_not_500_on_quota_create(
    client: AsyncClient,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
):
    """同一用户并发 GET /me 首次建配额行时不得 500（uq_analysis_quota 竞态）。"""
    import asyncio

    monkeypatch.setattr(settings, "QUOTA_MODE", "strict")
    results = await asyncio.gather(
        *[client.get("/v1/users/me", headers=auth_headers) for _ in range(8)]
    )
    assert all(r.status_code == 200 for r in results), [r.status_code for r in results]
    remaining = {r.json()["data"]["quota"]["analysis_remaining"] for r in results}
    assert remaining == {3}
