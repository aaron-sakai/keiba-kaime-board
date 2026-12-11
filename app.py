"""あとから直せない買い目掲示板（学習用MVP）

Pythonの標準ライブラリだけで動きます。
レースの締切前に買い目を投稿し、投稿後は編集も削除もできません。
ボックスやフォーメーションは、実際の買い目に展開してから保存します。
"""

import hashlib
import html
import itertools
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("BOARD_DB", os.path.join(BASE_DIR, "board.db"))
JST = timezone(timedelta(hours=9))

# 式別と、1点に必要な馬の数
BET_TYPES = {
    "単勝": 1,
    "複勝": 1,
    "馬連": 2,
    "ワイド": 2,
    "馬単": 2,
    "3連複": 3,
    "3連単": 3,
}
ORDERED_TYPES = {"馬単", "3連単"}  # 着順どおりでないと当たらない式別
METHODS = ["通常", "ボックス", "フォーメーション"]
MAX_TICKETS = 500
MAX_BODY_BYTES = 16 * 1024
MAX_POSTS_PER_IP = 20      # 10分あたり。デモの荒らし対策の最小限
POST_WINDOW_SECONDS = 10 * 60
_post_times = {}           # IPごとの投稿時刻。再起動で消える


def post_allowed(ip, now=None):
    """同じIPからの短時間の連続投稿だけを止める簡単な制限。"""
    now = now or now_jst()
    recent = [t for t in _post_times.get(ip, [])
              if (now - t).total_seconds() < POST_WINDOW_SECONDS]
    _post_times[ip] = recent
    if len(recent) >= MAX_POSTS_PER_IP:
        return False
    recent.append(now)
    return True

# デモレースの払戻金。すべて「100円あたり」の金額。
DEMO_PAYOUTS = {
    "単勝": {"3": 420},
    "複勝": {"3": 160, "7": 240, "11": 310},
    "馬連": {"3-7": 1850},
    "ワイド": {"3-7": 620, "3-11": 840, "7-11": 1120},
    "馬単": {"3-7": 3260},
    "3連複": {"3-7-11": 6840},
    "3連単": {"3-7-11": 12340},
}


def now_jst():
    return datetime.now(JST)


def connect():
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def ticket_text(ticket):
    return "-".join(str(number) for number in ticket)


def parse_number_list(text):
    """「3,5,7」や「3 5 7」を [3, 5, 7] にする。"""
    parts = [part for part in re.split(r"[\s,、]+", text.strip()) if part]
    try:
        numbers = [int(part) for part in parts]
    except ValueError:
        raise ValueError("馬番は数字で入力してください。")
    if any(number < 1 or number > 18 for number in numbers):
        raise ValueError("馬番は1から18で入力してください。")
    # 同じ欄に同じ馬を2回書いても1回として扱う。書いた順は残す。
    return list(dict.fromkeys(numbers))


def clean_ticket(bet_type, numbers):
    """1点分を決まった書き方にする。順不同の式別は小さい順に並べる。"""
    numbers = tuple(numbers)
    if len(numbers) != BET_TYPES[bet_type] or len(set(numbers)) != len(numbers):
        return None
    if bet_type not in ORDERED_TYPES:
        numbers = tuple(sorted(numbers))
    return numbers


def make_tickets(bet_type, method, normal_text="", box_text="", groups=None):
    """入力を、実際に買う買い目のリストに展開する。

    戻り値は (画面用の要約, [(3, 7, 11), ...])。
    同じ馬が重なる組み合わせと、重複した買い目はここで取り除く。
    """
    groups = groups or [[], [], []]
    needed = BET_TYPES[bet_type]
    tickets = []

    if method == "通常":
        # 買い目どうしは空白・改行・セミコロンで分ける。例: 3-7-11 3-5-7
        pieces = [p for p in re.split(r"[\s;；]+", normal_text.strip()) if p]
        if not pieces:
            raise ValueError("買い目を入力してください。")
        for piece in pieces:
            try:
                numbers = [int(part) for part in piece.split("-") if part]
            except ValueError:
                raise ValueError("買い目は「3-7-11」のように入力してください。")
            if any(number < 1 or number > 18 for number in numbers):
                raise ValueError("馬番は1から18で入力してください。")
            ticket = clean_ticket(bet_type, numbers)
            if ticket is None:
                raise ValueError("買い目の書き方が式別と合っていません。")
            tickets.append(ticket)
        tickets = sorted(set(tickets))
        shown = "、".join(ticket_text(t) for t in tickets[:3])
        if len(tickets) > 3:
            shown += " ほか"
        summary = f"{bet_type} 通常 {shown}"

    elif method == "ボックス":
        if needed == 1:
            raise ValueError("単勝・複勝は「通常」で馬番を並べてください。")
        numbers = parse_number_list(box_text)
        if len(numbers) < needed:
            raise ValueError("ボックスの馬が足りません。")
        if bet_type in ORDERED_TYPES:
            raw = itertools.permutations(numbers, needed)
        else:
            raw = itertools.combinations(numbers, needed)
        tickets = sorted({clean_ticket(bet_type, t) for t in raw})
        summary = f"{bet_type}ボックス {','.join(str(n) for n in numbers)}"

    elif method == "フォーメーション":
        if needed == 1:
            raise ValueError("単勝・複勝は「通常」で馬番を並べてください。")
        used_groups = groups[:needed]
        if any(not group for group in used_groups):
            raise ValueError("フォーメーションの欄をすべて入力してください。")
        found = set()
        for raw in itertools.product(*used_groups):
            ticket = clean_ticket(bet_type, raw)
            if ticket is not None:  # 同じ馬が重なったものは None になる
                found.add(ticket)
        tickets = sorted(found)
        group_text = " → ".join(
            ",".join(str(n) for n in group) for group in used_groups
        )
        summary = f"{bet_type}フォーメーション {group_text}"
    else:
        raise ValueError("買い方を確認してください。")

    if not tickets:
        raise ValueError("有効な買い目がありません。")
    if len(tickets) > MAX_TICKETS:
        raise ValueError(f"買い目は{MAX_TICKETS}点までにしてください。")
    return summary, tickets


def is_hit(bet_type, ticket, result):
    """result は1着・2着・3着の馬番。"""
    if bet_type == "単勝":
        return ticket == result[:1]
    if bet_type == "複勝":
        return ticket[0] in result
    if bet_type == "馬連":
        return set(ticket) == set(result[:2])
    if bet_type == "ワイド":
        return set(ticket).issubset(set(result))
    if bet_type == "馬単":
        return ticket == result[:2]
    if bet_type == "3連複":
        return set(ticket) == set(result)
    if bet_type == "3連単":
        return ticket == result
    return False


def calculate_result(bet_type, tickets, unit_amount, result, payouts):
    """結果確定後の払戻金などを計算する。結果がなければ None。

    payouts は100円あたり。複勝やワイドで複数当たれば全部足す。
    """
    if not result:
        return None
    hit_tickets = [t for t in tickets if is_hit(bet_type, t, result)]
    payout_table = payouts.get(bet_type, {})
    payout = sum(
        payout_table.get(ticket_text(t), 0) * unit_amount // 100
        for t in hit_tickets
    )
    total = unit_amount * len(tickets)
    return {
        "hit_tickets": hit_tickets,
        "total": total,
        "payout": payout,
        "profit": payout - total,
        "rate": payout / total * 100 if total else 0,
    }


def aggregate_results(items):
    """確定済み投稿を名前ごとに足す。ログインがないので同名＝同一人物とは限らない。"""
    people = {}
    for item in items:
        person = people.setdefault(
            item["name"], {"name": item["name"], "count": 0, "total": 0, "payout": 0}
        )
        person["count"] += 1
        person["total"] += item["total"]
        person["payout"] += item["payout"]
    for person in people.values():
        person["profit"] = person["payout"] - person["total"]
        person["rate"] = person["payout"] / person["total"] * 100
    return sorted(people.values(), key=lambda p: p["name"])


def make_hash(race_id, name, bet_type, method, summary, tickets_text,
              unit_amount, comment, created_at):
    """投稿内容と投稿日時をまとめてSHA-256にする。

    あとでDBの文字が1つでも変わると、計算し直した値が合わなくなる。
    """
    text = "|".join([
        str(race_id), name, bet_type, method, summary, tickets_text,
        str(unit_amount), comment, created_at,
    ])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def add_post(con, race_id, name, bet_type, method, summary, tickets,
             unit_amount, comment, created_at):
    created_text = created_at.isoformat(timespec="seconds")
    tickets_text = " ".join(ticket_text(t) for t in tickets)
    post_hash = make_hash(
        race_id, name, bet_type, method, summary, tickets_text,
        unit_amount, comment, created_text,
    )
    con.execute(
        """
        INSERT INTO posts
            (race_id, name, bet_type, numbers, amount, comment, created_at,
             post_hash, bet_method, bet_summary, tickets, ticket_count)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (race_id, name, bet_type, summary, unit_amount, comment, created_text,
         post_hash, method, summary, tickets_text, len(tickets)),
    )


def add_column_if_missing(con, table, column, definition):
    columns = [row[1] for row in con.execute(f"PRAGMA table_info({table})")]
    if column not in columns:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db():
    con = connect()
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS races (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            deadline TEXT NOT NULL,
            result TEXT,
            payouts TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            race_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            bet_type TEXT NOT NULL,
            numbers TEXT NOT NULL,
            amount INTEGER NOT NULL,
            comment TEXT NOT NULL,
            created_at TEXT NOT NULL,
            post_hash TEXT NOT NULL,
            bet_method TEXT NOT NULL DEFAULT '通常',
            bet_summary TEXT NOT NULL DEFAULT '',
            tickets TEXT NOT NULL DEFAULT '',
            ticket_count INTEGER NOT NULL DEFAULT 1,
            FOREIGN KEY (race_id) REFERENCES races(id)
        );
        """
    )
    # 古いDBにも新しい列を足すだけの、素直なマイグレーション。
    # 古い投稿は1点だけだったので、numbers をそのまま買い目として埋める。
    add_column_if_missing(con, "races", "payouts", "TEXT NOT NULL DEFAULT '{}'")
    add_column_if_missing(con, "posts", "bet_method", "TEXT NOT NULL DEFAULT '通常'")
    add_column_if_missing(con, "posts", "bet_summary", "TEXT NOT NULL DEFAULT ''")
    add_column_if_missing(con, "posts", "tickets", "TEXT NOT NULL DEFAULT ''")
    add_column_if_missing(con, "posts", "ticket_count", "INTEGER NOT NULL DEFAULT 1")
    con.execute(
        """
        UPDATE posts
        SET bet_summary = bet_type || ' 通常 ' || numbers,
            tickets = numbers, ticket_count = 1
        WHERE tickets = ''
        """
    )

    # 初回だけデモ用レースを入れる。実在のレースではありません。
    if con.execute("SELECT COUNT(*) FROM races").fetchone()[0] == 0:
        now = now_jst().replace(second=0, microsecond=0)
        races = [
            ("デモ競馬場 10R サンプルステークス", now - timedelta(hours=2),
             "3-7-11", json.dumps(DEMO_PAYOUTS, ensure_ascii=False)),
            ("デモ競馬場 11R 練習カップ", now + timedelta(hours=3), None, "{}"),
            ("デモ競馬場 12R 夕方記念", now + timedelta(days=1), None, "{}"),
        ]
        for title, deadline, result, payouts in races:
            con.execute(
                "INSERT INTO races (title, deadline, result, payouts) VALUES (?, ?, ?, ?)",
                (title, deadline.isoformat(timespec="seconds"), result, payouts),
            )

        # 画面確認用のサンプル投稿。全部、各レースの締切前の日時にしてある。
        samples = [
            # 3連単フォーメーション。同じ馬が重なる組み合わせは自動で除かれる。
            (1, "デモ・うま好き", "3連単", "フォーメーション",
             dict(groups=[[3], [5, 7], [5, 7, 11, 13]]), 100,
             "3頭でいく", now - timedelta(hours=3)),
            # ワイドボックスは、3着以内の組み合わせが複数当たる。
            (1, "デモ・うま好き", "ワイド", "ボックス",
             dict(box_text="3,7,11,13"), 200,
             "ワイドも少し", now - timedelta(hours=2, minutes=55)),
            (1, "デモ・週末だけ", "馬連", "通常",
             dict(normal_text="5-7 5-11"), 500,
             "5番から", now - timedelta(hours=2, minutes=50)),
            (2, "デモ・週末だけ", "3連複", "ボックス",
             dict(box_text="2,5,8,11,14"), 100,
             "広めにボックス", now - timedelta(minutes=20)),
        ]
        for race_id, name, bet_type, method, bet_input, amount, comment, when in samples:
            summary, tickets = make_tickets(bet_type, method, **bet_input)
            add_post(con, race_id, name, bet_type, method, summary, tickets,
                     amount, comment, when)
    # 日がたって受付中のデモレースがなくなったら、未来の分を足す。
    # これがないと、公開してしばらくすると何も投稿できなくなる。
    now = now_jst()
    deadlines = [datetime.fromisoformat(row[0])
                 for row in con.execute("SELECT deadline FROM races")]
    if not any(deadline > now for deadline in deadlines):
        start = now.replace(second=0, microsecond=0)
        for title, deadline in [
            ("デモ競馬場 11R 練習カップ", start + timedelta(hours=3)),
            ("デモ競馬場 12R 夕方記念", start + timedelta(days=1)),
        ]:
            con.execute(
                "INSERT INTO races (title, deadline, result, payouts) VALUES (?, ?, ?, ?)",
                (title, deadline.isoformat(timespec="seconds"), None, "{}"),
            )
    con.commit()
    con.close()


def parse_tickets(text):
    return [tuple(int(n) for n in piece.split("-")) for piece in text.split() if piece]


def short_time(text):
    return datetime.fromisoformat(text).strftime("%Y/%m/%d %H:%M")


def signed_yen(amount):
    return f"{amount:+,}円"


def render_page(message="", is_error=False):
    con = connect()
    races = con.execute("SELECT * FROM races ORDER BY deadline").fetchall()
    posts = con.execute(
        """
        SELECT posts.*, races.title AS race_title, races.result AS race_result,
               races.payouts AS race_payouts
        FROM posts JOIN races ON races.id = posts.race_id
        ORDER BY posts.id DESC LIMIT 100
        """
    ).fetchall()
    con.close()

    now = now_jst()
    race_rows = ""
    options = ""
    selected_done = False
    for race in races:
        deadline = datetime.fromisoformat(race["deadline"])
        closed = now >= deadline
        state = "締切" if closed else "受付中"
        result = race["result"] or "-"
        race_rows += (
            "<tr>"
            f"<td>{html.escape(race['title'])}</td>"
            f"<td>{short_time(race['deadline'])}</td>"
            f"<td>{state}</td><td>{html.escape(result)}</td>"
            "</tr>"
        )
        selected = ""
        if not closed and not selected_done:
            selected = " selected"
            selected_done = True
        # 締切済みも選べるように残す。最終判定はサーバー側で行うため。
        options += (
            f'<option value="{race["id"]}"{selected}>{html.escape(race["title"])}'
            f"（締切 {short_time(race['deadline'])}）</option>"
        )

    post_rows = ""
    confirmed = []
    for post in posts:
        tickets = parse_tickets(post["tickets"])
        total = post["amount"] * len(tickets)
        all_tickets = "、".join(ticket_text(t) for t in tickets)
        bet_html = (
            f"{html.escape(post['bet_summary'])}／{len(tickets)}点"
            f"<details><summary>全買い目を見る</summary>"
            f"<p class='tickets'>{html.escape(all_tickets)}</p></details>"
        )
        result = None
        if post["race_result"]:
            result_numbers = tuple(int(n) for n in post["race_result"].split("-"))
            payouts = json.loads(post["race_payouts"] or "{}")
            if payouts:
                result = calculate_result(
                    post["bet_type"], tickets, post["amount"], result_numbers, payouts
                )
        if result is None:
            result_html = "結果待ち" if not post["race_result"] else "払戻未登録"
        else:
            confirmed.append({
                "name": post["name"], "total": result["total"],
                "payout": result["payout"],
            })
            if result["hit_tickets"]:
                hits = "、".join(ticket_text(t) for t in result["hit_tickets"])
                judge = f"的中（{hits}）"
            else:
                judge = "はずれ"
            result_html = (
                f"{html.escape(judge)}<br>払戻 {result['payout']:,}円<br>"
                f"収支 {signed_yen(result['profit'])}<br>"
                f"回収率 {result['rate']:.1f}%"
            )
        post_rows += (
            "<tr>"
            f"<td>{short_time(post['created_at'])}</td>"
            f"<td>{html.escape(post['name'])}</td>"
            f"<td>{html.escape(post['race_title'])}</td>"
            f"<td>{bet_html}</td>"
            f"<td>1点 {post['amount']:,}円 × {len(tickets)}点<br>= {total:,}円</td>"
            f"<td>{result_html}</td>"
            f"<td>{html.escape(post['comment'])}</td>"
            f"<td class='hash'>{post['post_hash'][:12]}</td>"
            "</tr>"
        )
    if not post_rows:
        post_rows = "<tr><td colspan='8'>投稿はまだありません。</td></tr>"

    people_rows = ""
    for person in aggregate_results(confirmed):
        people_rows += (
            "<tr>"
            f"<td>{html.escape(person['name'])}</td><td>{person['count']}件</td>"
            f"<td>{person['total']:,}円</td><td>{person['payout']:,}円</td>"
            f"<td>{signed_yen(person['profit'])}</td><td>{person['rate']:.1f}%</td>"
            "</tr>"
        )
    if not people_rows:
        people_rows = "<tr><td colspan='6'>確定した投稿はまだありません。</td></tr>"

    message_html = ""
    if message:
        css_class = "error" if is_error else "ok"
        message_html = f'<p class="{css_class}">{html.escape(message)}</p>'

    bet_options = "".join(f"<option>{name}</option>" for name in BET_TYPES)
    method_options = "".join(f"<option>{name}</option>" for name in METHODS)
    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>あとから直せない買い目掲示板</title>
<link rel="stylesheet" href="/static/style.css">
</head>
<body>
<h1>あとから直せない買い目掲示板</h1>
<p>締切前に買い目を置いておく掲示板です。投稿後の編集・削除はできません。<br>
<span class="note">※表示されているレース・結果・払戻・投稿はデモデータです。</span></p>
<p>現在時刻：{now.strftime('%Y/%m/%d %H:%M')}</p>
{message_html}

<h2>レース</h2>
<div class="table-wrap"><table>
<tr><th>レース</th><th>締切</th><th>状態</th><th>結果（1〜3着）</th></tr>
{race_rows}
</table></div>
<p class="note">払戻は100円あたりです。</p>

<h2>投稿</h2>
<form method="post" action="/post" onsubmit="return confirm('投稿後は直せません。この内容で投稿しますか？');">
<p><label>名前<br><input name="name" maxlength="30" required></label></p>
<p><label>レース<br><select name="race_id">{options}</select></label></p>
<p><label>式別<br><select name="bet_type">{bet_options}</select></label></p>
<p><label>買い方<br>
<select name="bet_method" id="bet_method" onchange="showMethod()">{method_options}</select></label></p>

<div id="normal_fields">
<p><label>買い目（複数点は空白で分ける。例：3-7-11 3-5-7）<br>
<input name="normal_numbers" maxlength="1000" placeholder="3-7-11 3-5-7"></label></p>
<p class="note">単勝・複勝は「3 7 11」のように書いてください。</p>
</div>

<div id="box_fields" style="display:none">
<p><label>ボックスの馬番（例：3,5,7,11）<br>
<input name="box_numbers" maxlength="100" placeholder="3,5,7,11"></label></p>
</div>

<div id="formation_fields" style="display:none">
<p><label>1頭目（3連単なら1着。例：3）<br>
<input name="group1" maxlength="100" placeholder="3"></label></p>
<p><label>2頭目（3連単なら2着。例：5,7）<br>
<input name="group2" maxlength="100" placeholder="5,7"></label></p>
<p><label>3頭目（3頭の式別だけ。例：5,7,11,13）<br>
<input name="group3" maxlength="100" placeholder="5,7,11,13"></label></p>
<p class="note">流しもここで書けます。同じ馬が重なる買い目は除きます。</p>
</div>

<p><label>1点あたりの金額（円）<br>
<input type="number" name="amount" min="100" step="100" value="100" required></label></p>
<p><label>ひとこと<br><input name="comment" maxlength="80"></label></p>
<p><button type="submit">投稿する</button></p>
</form>

<h2>買い目一覧</h2>
<div class="table-wrap"><table>
<tr><th>投稿日時</th><th>名前</th><th>レース</th><th>買い目</th><th>購入金額</th><th>結果</th><th>ひとこと</th><th>ハッシュ</th></tr>
{post_rows}
</table></div>

<h2>集計（結果確定分）</h2>
<p class="note">※ログイン制ではないので、同じ名前でも同じ人とは限りません。</p>
<div class="table-wrap"><table>
<tr><th>名前</th><th>確定済み投稿</th><th>購入合計</th><th>払戻合計</th><th>収支</th><th>回収率</th></tr>
{people_rows}
</table></div>

<hr>
<p class="note">デモデータの掲示板です。馬券の購入はできません。</p>
<script>
// 買い方に合う入力欄だけ見せる、小さな切り替え。
function showMethod() {{
  var method = document.getElementById('bet_method').value;
  document.getElementById('normal_fields').style.display = method === '通常' ? '' : 'none';
  document.getElementById('box_fields').style.display = method === 'ボックス' ? '' : 'none';
  document.getElementById('formation_fields').style.display = method === 'フォーメーション' ? '' : 'none';
}}
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def send_html(self, body, status=200):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            self.send_html(render_page())
        elif path == "/static/style.css":
            css_path = os.path.join(BASE_DIR, "static", "style.css")
            with open(css_path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/css; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_html("<h1>404</h1><p>ページがありません。</p>", 404)

    def do_POST(self):
        if urlparse(self.path).path != "/post":
            self.send_html("<h1>404</h1>", 404)
            return

        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            self.send_html(render_page("入力が長すぎます。", True), 400)
            return
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        value = lambda key: form.get(key, [""])[0].strip()

        try:
            race_id = int(value("race_id"))
            unit_amount = int(value("amount"))
        except ValueError:
            self.send_html(render_page("入力内容を確認してください。", True), 400)
            return

        name = value("name")
        bet_type = value("bet_type")
        method = value("bet_method")
        comment = value("comment")
        if not name or bet_type not in BET_TYPES or method not in METHODS:
            self.send_html(render_page("名前・式別・買い方を確認してください。", True), 400)
            return
        if unit_amount < 100 or unit_amount > 100000 or unit_amount % 100 != 0:
            self.send_html(render_page("金額は100円単位・1点10万円までで入力してください。", True), 400)
            return
        # 画面の maxlength は直接送信では効かないので、サーバーでも見る。
        if len(name) > 30 or len(comment) > 80 or len(value("normal_numbers")) > 1000 \
                or len(value("box_numbers")) > 100 or len(value("group1")) > 100 \
                or len(value("group2")) > 100 or len(value("group3")) > 100:
            self.send_html(render_page("入力が長すぎます。", True), 400)
            return

        try:
            summary, tickets = make_tickets(
                bet_type,
                method,
                normal_text=value("normal_numbers"),
                box_text=value("box_numbers"),
                groups=[
                    parse_number_list(value("group1")),
                    parse_number_list(value("group2")),
                    parse_number_list(value("group3")),
                ],
            )
        except ValueError as error:
            self.send_html(render_page(str(error), True), 400)
            return

        con = connect()
        race = con.execute("SELECT * FROM races WHERE id = ?", (race_id,)).fetchone()
        if race is None:
            con.close()
            self.send_html(render_page("レースが見つかりません。", True), 400)
            return

        # ここが大事。ブラウザの時刻ではなく、サーバーで今の時刻を取る。
        submitted_at = now_jst()
        deadline = datetime.fromisoformat(race["deadline"])
        if submitted_at >= deadline:
            con.close()
            self.send_html(
                render_page("締切を過ぎているので投稿できません。", True), 400
            )
            return

        if not post_allowed(self.client_address[0]):
            con.close()
            self.send_html(render_page("短時間の投稿が多すぎます。少し待ってください。", True), 429)
            return
        if not post_allowed(self.client_address[0]):
            con.close()
            self.send_html(render_page("短時間の投稿が多すぎます。少し待ってください。", True), 429)
            return
        add_post(con, race_id, name, bet_type, method, summary, tickets,
                 unit_amount, comment, submitted_at)
        con.commit()
        con.close()
        self.send_html(render_page(
            f"{len(tickets)}点、合計{unit_amount * len(tickets):,}円で投稿しました。"
            "投稿後は編集も削除もできません。"
        ))


if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")  # 公開先から届くようにする
    print(f"http://127.0.0.1:{port}/ で起動しました")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
