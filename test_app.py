"""買い目の展開・払戻計算と、サーバーの基本の動きを確認するテスト。"""

import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import app

RESULT = (3, 7, 11)

# 3連単フォーメーション：同じ馬が重なる 3-5-5 や 3-7-7 は除かれて6点。
summary, tickets = app.make_tickets(
    "3連単", "フォーメーション", groups=[[3], [5, 7], [5, 7, 11, 13]]
)
assert summary == "3連単フォーメーション 3 → 5,7 → 5,7,11,13"
assert len(tickets) == 6
assert (3, 7, 11) in tickets and (3, 5, 5) not in tickets
result = app.calculate_result("3連単", tickets, 100, RESULT, app.DEMO_PAYOUTS)
assert result["hit_tickets"] == [(3, 7, 11)]
assert result["total"] == 600
assert result["payout"] == 12340
assert result["profit"] == 11740
assert round(result["rate"], 1) == 2056.7

# 順序が違う3連単・馬単は当たらず、順不同の3連複・馬連は当たる。
assert not app.is_hit("3連単", (3, 11, 7), RESULT)
assert not app.is_hit("馬単", (7, 3), RESULT)
assert app.is_hit("3連複", (3, 7, 11), RESULT)
assert app.is_hit("馬連", (3, 7), RESULT)
assert app.is_hit("複勝", (11,), RESULT)
assert app.is_hit("ワイド", (7, 11), RESULT)

# ボックス：3連単4頭は24点、3連複4頭は4点。
assert len(app.make_tickets("3連単", "ボックス", box_text="3,5,7,11")[1]) == 24
assert len(app.make_tickets("3連複", "ボックス", box_text="3,5,7,11")[1]) == 4

# 流し相当：3連複で3番軸、相手4頭なら6点。
_, nagashi = app.make_tickets(
    "3連複", "フォーメーション", groups=[[3], [5, 7, 11, 13], [5, 7, 11, 13]]
)
assert len(nagashi) == 6

# 通常の複数点。書き順が違うだけの馬連は重複として1点になる。
_, normal = app.make_tickets("馬連", "通常", normal_text="7-3 3-7 5-7")
assert normal == [(3, 7), (5, 7)]

# ワイドボックスは複数当たる。200円×6点で、払戻は3点分を合計する。
_, wide = app.make_tickets("ワイド", "ボックス", box_text="3,7,11,13")
wide_result = app.calculate_result("ワイド", wide, 200, RESULT, app.DEMO_PAYOUTS)
assert len(wide_result["hit_tickets"]) == 3
assert wide_result["total"] == 1200
assert wide_result["payout"] == (620 + 840 + 1120) * 2
assert wide_result["profit"] == 3960
assert round(wide_result["rate"], 1) == 430.0

# 複勝の複数点も、当たった馬の払戻を全部足す。
_, place = app.make_tickets("複勝", "通常", normal_text="3 7 13")
place_result = app.calculate_result("複勝", place, 100, RESULT, app.DEMO_PAYOUTS)
assert place_result["payout"] == 160 + 240

# 投稿者別集計。
people = app.aggregate_results([
    {"name": "太郎", "total": 600, "payout": 12340},
    {"name": "太郎", "total": 1200, "payout": 5160},
    {"name": "花子", "total": 1000, "payout": 0},
])
taro = [p for p in people if p["name"] == "太郎"][0]
assert taro["count"] == 2 and taro["total"] == 1800
assert taro["payout"] == 17500 and taro["profit"] == 15700
assert round(taro["rate"], 1) == 972.2

# 投稿の連続制限。20件までは通り、21件目は止まる。
for _ in range(20):
    assert app.post_allowed("192.0.2.1")
assert not app.post_allowed("192.0.2.1")

# デモレースが全部締切済みでも、起動時に未来の分が足される。
with tempfile.TemporaryDirectory() as folder:
    old_db = app.DB_PATH
    app.DB_PATH = os.path.join(folder, "old.db")
    try:
        app.init_db()
        con = app.connect()
        con.execute("UPDATE races SET deadline = '2020-01-01T00:00:00+09:00'")
        con.commit(); con.close()
        app.init_db()
        con = app.connect()
        deadlines = [r[0] for r in con.execute("SELECT deadline FROM races")]
        con.close()
        assert any(d > app.now_jst().isoformat() for d in deadlines)
    finally:
        app.DB_PATH = old_db

PORT = 8765
URL = f"http://127.0.0.1:{PORT}"


def post(data):
    body = urllib.parse.urlencode(data).encode()
    request = urllib.request.Request(URL + "/post", data=body)
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


with tempfile.TemporaryDirectory() as folder:
    env = os.environ.copy()
    env["PORT"] = str(PORT)
    env["BOARD_DB"] = os.path.join(folder, "test.db")
    server = subprocess.Popen([sys.executable, "app.py"], env=env)
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(URL)
                break
            except OSError:
                time.sleep(0.1)

        # レース2は締切前。複雑な買い目を実際に投稿する。
        status, page = post({
            "name": "テスト投稿者", "race_id": "2", "bet_type": "3連単",
            "bet_method": "フォーメーション", "group1": "5",
            "group2": "2,7", "group3": "2,3,7,11",
            "amount": "100", "comment": "締切前テスト",
        })
        assert status == 200 and "テスト投稿者" in page
        assert "3連単フォーメーション 5 → 2,7 → 2,3,7,11／6点" in page
        assert "5-2-3" in page  # 展開した全買い目の中身

        # レース1は締切済み。
        status, page = post({
            "name": "遅れた人", "race_id": "1", "bet_type": "単勝",
            "bet_method": "通常", "normal_numbers": "3",
            "amount": "500", "comment": "締切後テスト",
        })
        assert status == 400 and "締切を過ぎている" in page

        # 名前にタグを入れても、そのまま実行される形では出ない。
        status, page = post({
            "name": "<script>alert(1)</script>", "race_id": "2", "bet_type": "単勝",
            "bet_method": "通常", "normal_numbers": "3", "amount": "100", "comment": "",
        })
        assert status == 200 and "<script>alert(1)</script>" not in page
        assert "&lt;script&gt;" in page

        # 画面を経由しない長すぎる入力もサーバーで拒否する。
        status, page = post({
            "name": "あ" * 31, "race_id": "2", "bet_type": "単勝",
            "bet_method": "通常", "normal_numbers": "3", "amount": "100", "comment": "",
        })
        assert status == 400

        with urllib.request.urlopen(URL) as response:
            page = response.read().decode()
        assert "テスト投稿者" in page
        assert "遅れた人" not in page
        assert "的中" in page and "回収率" in page
        assert "集計（結果確定分）" in page
        assert "結果待ち" in page
        print("OK: 複雑な買い目・払戻と回収率・集計・締切前投稿・締切後拒否・XSS/長さ/連続投稿の制限・デモ期限")
    finally:
        server.terminate()
        server.wait(timeout=5)
