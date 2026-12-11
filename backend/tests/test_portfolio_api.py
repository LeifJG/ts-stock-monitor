# ============================================================
# test_portfolio_api.py — 持仓接口的 updatedAt 与 body 兼容性
# ------------------------------------------------------------
# 这两条都是「前端明明做了同步、却静默不生效」的真事故：
#
#   1. GET 不返回 updatedAt
#      → 前端记不下「已同步版本」，服务端被银河同步脚本改动后，
#        前端旧数据一保存就把它覆盖掉。实测 syncedAt 一直是 0。
#
#   2. POST 只收裸数组，而前端 usePortfolio 发的是 { data: [...] }
#      → 前端推送一直 400，服务端数据永远停在旧状态，且本地看不出失败。
#
# ⚠ 测试用临时目录，绝不碰 data/portfolio.json。
# ============================================================

import json

import pytest
from fastapi.testclient import TestClient

from app.services import portfolio_store as store


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """把 store 的文件路径指向临时目录，再拿真实 FastAPI app 的 client"""
    pf = tmp_path / "portfolio.json"
    pf.write_text(json.dumps([
        {"code": "888001", "shares": 100, "cost": 1.5, "dividends": []},
    ], ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(store, "PORTFOLIO_FILE", pf)
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setattr(store, "BACKUP_DIR", tmp_path / "backup", raising=False)

    from app.main import app
    return TestClient(app), pf


# ── GET 必须带 updatedAt ────────────────────────────────

def test_get_returns_updated_at(client):
    c, _ = client
    r = c.get("/api/v1/portfolio")
    assert r.status_code == 200
    body = r.json()
    assert "updatedAt" in body, "缺少 updatedAt，前端无法判断服务端版本"
    assert isinstance(body["updatedAt"], int)
    assert body["updatedAt"] > 0
    assert len(body["data"]) == 1


def test_get_updated_at_reflects_file_mtime(client):
    """文件被外部改动后 updatedAt 必须变新，否则前端察觉不到银河同步"""
    c, pf = client
    first = c.get("/api/v1/portfolio").json()["updatedAt"]

    import os, time
    time.sleep(0.05)
    pf.write_text(json.dumps([
        {"code": "888002", "shares": 200, "cost": 2.0, "dividends": []},
    ], ensure_ascii=False), encoding="utf-8")
    os.utime(pf, None)

    second = c.get("/api/v1/portfolio").json()["updatedAt"]
    assert second > first, f"mtime 变了但 updatedAt 没变：{first} → {second}"


# ── POST 必须兼容两种 body ──────────────────────────────

def test_post_accepts_wrapped_data(client):
    """前端 usePortfolio 发的是 { data: [...] } —— 这条曾经一直 400"""
    c, pf = client
    r = c.post("/api/v1/portfolio", json={"data": [
        {"code": "888003", "shares": 300, "cost": 3.0, "dividends": []},
    ]})
    assert r.status_code == 200, r.text
    assert r.json()["count"] == 1
    saved = json.loads(pf.read_text(encoding="utf-8"))
    assert saved[0]["code"] == "888003"


def test_post_still_accepts_bare_array(client):
    """老调用（裸数组）不能因为兼容改动而失效"""
    c, pf = client
    r = c.post("/api/v1/portfolio", json=[
        {"code": "888004", "shares": 400, "cost": 4.0, "dividends": []},
        {"code": "888005", "shares": 500, "cost": 5.0, "dividends": []},
    ])
    assert r.status_code == 200, r.text
    assert r.json()["count"] == 2
    assert len(json.loads(pf.read_text(encoding="utf-8"))) == 2


def test_post_rejects_non_list(client):
    c, _ = client
    r = c.post("/api/v1/portfolio", json={"data": "not-a-list"})
    assert r.status_code == 400


def test_post_returns_updated_at(client):
    """POST 也要回 updatedAt，前端存成「已同步版本」用"""
    c, _ = client
    r = c.post("/api/v1/portfolio", json={"data": [
        {"code": "888006", "shares": 600, "cost": 6.0, "dividends": []},
    ]})
    body = r.json()
    assert body["updatedAt"] > 0
    # 与紧接着的 GET 一致
    assert c.get("/api/v1/portfolio").json()["updatedAt"] == body["updatedAt"]
