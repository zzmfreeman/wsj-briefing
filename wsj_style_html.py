#!/usr/bin/env python3
"""WSJ 卡片流 HTML 生成器 v5
- 顶部统计 + 板块筛选 + 搜索
- 每篇报道一张卡片：封面图、分类标签、时间、阅读时长、标题、导语
- 点击卡片弹出详情（大图、核心事实、洞察、原文链接）
- 洞察不再出现在首屏
- 按重要度排序，前 5 篇进入「今日精读」
"""

import html as _html
import re
from datetime import datetime, timedelta, timezone

SH_TZ = timezone(timedelta(hours=8))

SECTION_COLORS = {
    '🇨🇳 中文版':   '#c41e3a',
    '💻 Tech':     '#0066cc',
    '📈 Markets':  '#00853e',
    '🌍 World':    '#333',
    '🏢 Business': '#8b572a',
    '📌 未读回顾':  '#6b3fa0',
}

SECTION_WEIGHT = {
    '🇨🇳 中文版': 20,
    '💻 Tech': 15,
    '📈 Markets': 15,
    '🌍 World': 10,
    '🏢 Business': 10,
}

KEYWORDS_HOT = ['AI', '人工智能', '芯片', '英伟达', '关税', '美联储', '利率', '通胀',
                '中国', '美国', '特朗普', '战争', '制裁', '衰退', '油价', '股市']


def _parse_summary(summary):
    """解析结构化摘要，返回 (bullets list, insight str)"""
    if not summary:
        return ([], "")

    bullets = []
    insight = ""

    if "|||BULLETS|||" in summary:
        parts = summary.split("|||INSIGHT|||")
        bullet_part = parts[0]
        insight = parts[1].strip() if len(parts) > 1 else ""

        bullet_lines = bullet_part.replace("|||BULLETS|||", "").split("|||")
        bullets = [b.strip() for b in bullet_lines if b.strip()]
        prefixes = ["核心事实：", "关键细节：", "影响："]
        for i, b in enumerate(bullets):
            if i < len(prefixes) and not b.startswith(prefixes[i]):
                for p in prefixes:
                    if b.startswith(p):
                        b = b[len(p):]
                        break
                bullets[i] = prefixes[i] + b
    else:
        sentences = re.split(r'(?<=[。！？])\s*', summary)
        bullets = [s.strip() for s in sentences if len(s.strip()) > 10][:3]

    return (bullets, insight)


def _published_dt(a):
    pub = a.get('published', '')
    if not pub:
        return None
    try:
        dt = datetime.fromisoformat(pub.replace('Z', '+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _importance(a, now):
    """透明启发式：新鲜度 + 板块 + 内容完整度 + 热点词。不是模型评分。"""
    score = 0
    dt = _published_dt(a)
    if dt:
        hours = max(0.0, (now - dt.astimezone(SH_TZ)).total_seconds() / 3600)
        score += 40 if hours <= 12 else 30 if hours <= 24 else 20 if hours <= 48 else 10
    score += SECTION_WEIGHT.get(a.get('section', ''), 5)
    if a.get('image'):
        score += 8
    bullets, _ = _parse_summary(a.get('ai_summary') or a.get('summary') or '')
    score += 8 if len(bullets) >= 2 else 0
    title = (a.get('title') or '') + ' ' + (a.get('lead') or '')
    if any(k in title for k in KEYWORDS_HOT):
        score += 10
    return score


def _read_minutes(a):
    text = (a.get('lead') or '') + (a.get('ai_summary') or '') + (a.get('summary') or '')
    chars = len(re.sub(r'[\s|]+', '', text))
    return max(1, round(chars / 400))


def _thumb(url, width=480):
    if not url:
        return ''
    if 'width=' in url:
        return re.sub(r'width=\d+', 'width=%d' % width, url)
    return url + ('&' if '?' in url else '?') + 'width=%d' % width


def _card(a, num, level):
    """生成单篇文章卡片（网格卡片 + 弹层详情）"""
    raw_title = a.get('title', '') or ''
    title_en = a.get('title_en', '') or ''
    url = a.get('url') or a.get('link', '') or ''
    img = a.get('image', '') or ''
    img_caption = a.get('image_caption', '') or ''
    lead = a.get('lead', '') or ''
    lead_en = a.get('lead_en', '') or ''
    summary = a.get('ai_summary', '') or a.get('summary', '') or ''
    section = a.get('section', '') or ''
    source = a.get('source', '')

    e = lambda v: _html.escape(str(v), quote=False)
    ea = lambda v: _html.escape(str(v), quote=True)

    sec_color = SECTION_COLORS.get(section, '#333')
    is_rss = source == 'rss'

    bullets, insight = _parse_summary(summary)

    time_str = ''
    dt = _published_dt(a)
    if dt:
        time_str = dt.astimezone(SH_TZ).strftime('%m-%d %H:%M')
    elif a.get('published'):
        time_str = str(a.get('published'))[:10]

    title_en_html = f'<p class="card-title-en">{e(title_en)}</p>' if (is_rss and title_en and title_en != raw_title) else ''
    lead_en_html = f'<p class="card-dek-en">{e(lead_en)}</p>' if (is_rss and lead_en and lead_en != lead) else ''

    media = (f'<div class="card-media"><img src="{ea(_thumb(img))}" alt="" loading="lazy" '
             f'onerror="this.parentElement.classList.add(\'no-img\')"></div>'
             if img else '<div class="card-media no-img"></div>')

    hero = (f'<figure class="card-hero"><img src="{ea(img)}" alt="" loading="lazy" '
            f'onerror="this.parentElement.style.display=\'none\'">'
            + (f'<figcaption>{e(img_caption)}</figcaption>' if img_caption else '') + '</figure>') if img else ''

    bullets_html = ''
    if bullets:
        bullets_html = '<ul class="card-bullets">' + ''.join(f'<li>{e(b)}</li>' for b in bullets) + '</ul>'
    elif summary:
        bullets_html = f'<p class="card-body-text">{e(summary)}</p>'

    insight_html = ''
    if insight:
        insight_html = f'<div class="card-insight"><span class="insight-label">洞察</span><p>{e(insight)}</p></div>'

    link_html = f'<a href="{ea(url)}" target="_blank" rel="noopener" class="card-cta">阅读原文 &rarr;</a>' if url else ''

    return f'''
    <article class="card" id="card-{num}" data-section="{ea(section)}" data-title="{ea(raw_title)}" data-level="{level}">
      {media}
      <div class="card-body">
        <div class="card-meta">
          <span class="card-section" style="background:{sec_color}">{e(section)}</span>
          {f'<time class="card-time">{e(time_str)}</time>' if time_str else ''}
          <span class="card-read">≈{_read_minutes(a)} 分钟</span>
        </div>
        <h3 class="card-title">{e(raw_title)}</h3>
        {title_en_html}
        <p class="card-dek">{e(lead)}</p>
        {lead_en_html}
        <div class="card-foot"><span class="card-more">详情 →</span></div>
      </div>
      <div class="card-detail" hidden>
        {hero}
        {bullets_html}
        {insight_html}
        {link_html}
      </div>
    </article>'''


def generate_html(articles, date_str, generated_at):
    """生成卡片流 HTML 页面"""

    now = datetime.now(SH_TZ)
    scored = []
    for a in articles:
        scored.append((_importance(a, now), a))
    scored.sort(key=lambda x: x[0], reverse=True)

    cards = []
    top_items = []
    for num, (score, a) in enumerate(scored, 1):
        level = 'high' if score >= 60 else 'medium' if score >= 40 else 'low'
        cards.append(_card(a, num, level))
        if num <= 5:
            top_items.append((num, a))

    cards_html = '\n'.join(cards)

    top_html = ''
    if top_items:
        rows = ''.join(
            f'<li><a href="#card-{n}" data-card="card-{n}">'
            f'<span class="top-num">{i}</span>'
            f'<span class="top-text"><strong>{_html.escape(str(a.get("title", "")))}</strong>'
            f'<em>{_html.escape(str(a.get("lead", ""))[:90])}</em></span></a></li>'
            for i, (n, a) in enumerate(top_items, 1)
        )
        top_html = f'<section class="top5"><h2>今日精读 <span>按新鲜度与板块权重排序</span></h2><ol>{rows}</ol></section>'

    sections = {}
    for a in articles:
        s = a.get('section', '')
        sections[s] = sections.get(s, 0) + 1

    total = len(articles)
    pie_parts = []
    angle = 0
    for sec in SECTION_COLORS:
        if sec not in sections:
            continue
        pct = sections[sec] / total if total else 0
        end_angle = angle + pct * 360
        pie_parts.append(f"{SECTION_COLORS.get(sec, '#333')} {angle}deg {end_angle}deg")
        angle = end_angle
    for sec, count in sections.items():
        if sec in SECTION_COLORS:
            continue
        pct = count / total if total else 0
        end_angle = angle + pct * 360
        pie_parts.append(f"{SECTION_COLORS.get(sec, '#333')} {angle}deg {end_angle}deg")
        angle = end_angle
    pie_css = " ".join(pie_parts)

    filter_btns = '<button class="filter-btn active" data-filter="all">全部</button>'
    for sec in SECTION_COLORS:
        if sec in sections:
            filter_btns += f'<button class="filter-btn" data-filter="{sec}">{sec} <span class="filter-count">{sections[sec]}</span></button>'
    for sec, count in sections.items():
        if sec not in SECTION_COLORS:
            filter_btns += f'<button class="filter-btn" data-filter="{sec}">{sec} <span class="filter-count">{count}</span></button>'

    return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>WSJ日报 — {date_str}</title>
    <style>
        *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}

        :root {{
            --bg: #f0f2f5;
            --card-bg: #fff;
            --text: #1a1a1a;
            --text-sec: #666;
            --text-light: #999;
            --accent: #c41e3a;
            --border: #e3e5e8;
            --shadow: 0 1px 3px rgba(0,0,0,0.07);
            --shadow-hover: 0 8px 24px rgba(0,0,0,0.14);
            --insight-bg: #f0f4ff;
            --insight-border: #4a7ab5;
        }}

        body {{
            font-family: 'Helvetica Neue', Helvetica, Arial, sans-serif;
            background: var(--bg);
            color: var(--text);
            line-height: 1.55;
            -webkit-font-smoothing: antialiased;
        }}

        /* ── 顶部 ── */
        .dashboard-header {{
            background: var(--card-bg);
            border-bottom: 1px solid var(--border);
            padding: 12px 20px;
            position: sticky;
            top: 0;
            z-index: 100;
            display: flex;
            align-items: center;
            gap: 16px;
            flex-wrap: wrap;
        }}
        .dashboard-header h1 {{ font-size: 20px; font-weight: 700; color: var(--accent); letter-spacing: -0.3px; }}
        .dashboard-header h1 span {{ color: var(--text); }}
        .stat-pill {{ display: flex; align-items: center; gap: 6px; font-size: 13px; color: var(--text-sec); }}
        .stat-pill strong {{ color: var(--text); font-size: 16px; }}
        .pie-chart {{ width: 28px; height: 28px; border-radius: 50%; background: conic-gradient({pie_css}); position: relative; flex-shrink: 0; }}
        .pie-chart::after {{ content: ''; position: absolute; top: 50%; left: 50%; transform: translate(-50%, -50%); width: 14px; height: 14px; border-radius: 50%; background: var(--card-bg); }}
        .search-box {{ margin-left: auto; padding: 6px 14px; border: 1px solid var(--border); border-radius: 20px; font-size: 13px; width: 200px; outline: none; }}
        .search-box:focus {{ border-color: var(--accent); }}

        /* ── 布局 ── */
        .dashboard-body {{ display: flex; max-width: 1240px; margin: 0 auto; padding: 14px; gap: 6px; }}
        .sidebar {{ width: 168px; flex-shrink: 0; position: sticky; top: 62px; align-self: flex-start; padding: 12px; background: var(--card-bg); border-radius: 10px; box-shadow: var(--shadow); }}
        .sidebar h3 {{ font-size: 11px; text-transform: uppercase; color: var(--text-light); letter-spacing: 1px; margin-bottom: 8px; }}
        .filter-btn {{ display: flex; align-items: center; justify-content: space-between; width: 100%; text-align: left; padding: 6px 9px; margin-bottom: 3px; border: none; background: none; font-size: 12.5px; cursor: pointer; border-radius: 6px; color: var(--text-sec); }}
        .filter-btn:hover {{ background: var(--bg); }}
        .filter-btn.active {{ background: var(--accent); color: #fff; font-weight: 600; }}
        .filter-count {{ font-size: 11px; color: var(--text-light); background: var(--bg); padding: 1px 6px; border-radius: 8px; }}
        .filter-btn.active .filter-count {{ background: rgba(255,255,255,0.2); color: rgba(255,255,255,0.85); }}

        .main-col {{ flex: 1; min-width: 0; }}

        /* ── 今日精读 ── */
        .top5 {{ background: var(--card-bg); border-radius: 10px; box-shadow: var(--shadow); padding: 14px 16px; margin-bottom: 14px; }}
        .top5 h2 {{ font-size: 14px; font-weight: 700; color: var(--accent); margin-bottom: 8px; display: flex; align-items: baseline; gap: 8px; }}
        .top5 h2 span {{ font-size: 11px; color: var(--text-light); font-weight: 400; }}
        .top5 ol {{ list-style: none; }}
        .top5 li {{ border-top: 1px solid #f0f0f0; }}
        .top5 li:first-child {{ border-top: none; }}
        .top5 a {{ display: flex; gap: 10px; padding: 7px 2px; text-decoration: none; color: var(--text); }}
        .top5 a:hover {{ color: var(--accent); }}
        .top-num {{ font-size: 13px; font-weight: 800; color: var(--border); min-width: 18px; }}
        .top-text {{ display: flex; flex-direction: column; min-width: 0; }}
        .top-text strong {{ font-size: 13.5px; font-weight: 600; line-height: 1.35; }}
        .top-text em {{ font-style: normal; font-size: 12px; color: var(--text-sec); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}

        /* ── 卡片网格 ── */
        .card-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 14px; align-items: start; }}

        .card {{ background: var(--card-bg); border-radius: 10px; box-shadow: var(--shadow); overflow: hidden; cursor: pointer; transition: box-shadow .18s, transform .18s; display: flex; flex-direction: column; }}
        .card:hover {{ box-shadow: var(--shadow-hover); transform: translateY(-1px); }}
        .card.hidden {{ display: none; }}

        .card-media {{ aspect-ratio: 16 / 9; background: #dfe3e8; overflow: hidden; }}
        .card-media img {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
        .card-media.no-img {{ background: linear-gradient(135deg, #e8ebef 0%, #d5dae1 100%); }}

        .card-body {{ padding: 11px 13px 9px; display: flex; flex-direction: column; gap: 5px; }}

        .card-meta {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
        .card-section {{ font-size: 10px; font-weight: 700; color: #fff; padding: 2px 7px; border-radius: 9px; white-space: nowrap; }}
        .card-time, .card-read {{ font-size: 11px; color: var(--text-light); white-space: nowrap; }}

        .card-title {{ font-size: 15px; font-weight: 700; line-height: 1.35; color: var(--text); display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }}
        .card-title-en {{ font-size: 11.5px; font-style: italic; color: var(--text-light); line-height: 1.35; display: -webkit-box; -webkit-line-clamp: 1; -webkit-box-orient: vertical; overflow: hidden; }}
        .card-dek {{ font-size: 12.5px; color: var(--text-sec); line-height: 1.5; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }}
        .card-dek-en {{ display: none; }}

        .card-foot {{ margin-top: auto; padding-top: 4px; }}
        .card-more {{ font-size: 11px; font-weight: 600; color: var(--accent); letter-spacing: .5px; }}

        .card-detail {{ display: none; }}

        /* ── 弹层 ── */
        .modal-mask {{ position: fixed; inset: 0; background: rgba(15,18,22,.55); display: none; z-index: 500; padding: 24px 14px; overflow-y: auto; }}
        .modal-mask.open {{ display: block; }}
        .modal {{ background: #fff; max-width: 760px; margin: 0 auto; border-radius: 12px; overflow: hidden; box-shadow: 0 20px 60px rgba(0,0,0,.3); }}
        .modal-head {{ display: flex; align-items: flex-start; gap: 10px; padding: 14px 16px 8px; }}
        .modal-head h2 {{ font-size: 17px; font-weight: 700; line-height: 1.4; flex: 1; }}
        .modal-close {{ border: none; background: #f0f0f0; width: 28px; height: 28px; border-radius: 50%; font-size: 15px; cursor: pointer; color: #555; flex-shrink: 0; }}
        .modal-meta {{ display: flex; gap: 8px; flex-wrap: wrap; padding: 0 16px 10px; }}
        .modal-body {{ padding: 0 16px 20px; }}
        .modal-body .card-hero img {{ width: 100%; border-radius: 6px; }}
        .modal-body .card-hero figcaption {{ font-size: 12px; color: var(--text-sec); font-style: italic; margin: 4px 0 10px; }}
        .modal-body .card-bullets {{ list-style: none; margin: 0 0 12px; }}
        .modal-body .card-bullets li {{ position: relative; padding-left: 16px; margin-bottom: 7px; font-size: 14px; line-height: 1.6; }}
        .modal-body .card-bullets li::before {{ content: ''; position: absolute; left: 0; top: 8px; width: 5px; height: 5px; border-radius: 50%; background: var(--accent); }}
        .modal-body .card-body-text {{ font-size: 14px; color: var(--text-sec); line-height: 1.65; margin-bottom: 10px; }}
        .modal-body .card-insight {{ background: var(--insight-bg); border-left: 3px solid var(--insight-border); border-radius: 0 6px 6px 0; padding: 9px 12px; margin-bottom: 12px; }}
        .modal-body .insight-label {{ font-size: 10px; font-weight: 700; letter-spacing: 1px; color: var(--insight-border); display: block; margin-bottom: 2px; }}
        .modal-body .card-insight p {{ font-size: 13px; line-height: 1.55; }}
        .modal-body .card-cta {{ display: inline-block; font-size: 12px; font-weight: 700; color: var(--accent); text-decoration: none; letter-spacing: .5px; }}
        .modal-body .card-cta:hover {{ text-decoration: underline; }}

        /* ── 页脚 ── */
        .page-footer {{ max-width: 1240px; margin: 0 auto; padding: 16px 20px 40px; font-size: 11px; color: var(--text-light); text-align: center; }}

        @media (max-width: 900px) {{
            .sidebar {{ display: none; }}
            .dashboard-body {{ padding: 10px; }}
            .card-grid {{ grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 10px; }}
        }}
        @media (max-width: 560px) {{
            .card-grid {{ grid-template-columns: 1fr; }}
            .search-box {{ width: 130px; }}
            .top5 {{ padding: 12px; }}
        }}
    </style>
</head>
<body>
    <header class="dashboard-header">
        <h1>WSJ <span>日报</span></h1>
        <div class="stat-pill"><strong>{total}</strong> 篇</div>
        <div class="pie-chart"></div>
        <input class="search-box" type="text" placeholder="搜索标题..." oninput="filterSearch(this.value)">
    </header>

    <div class="dashboard-body">
        <aside class="sidebar">
            <h3>板块筛选</h3>
            {filter_btns}
        </aside>
        <main class="main-col">
            {top_html}
            <div class="card-grid">
                {cards_html}
            </div>
        </main>
    </div>

    <div class="modal-mask" id="modalMask" onclick="if(event.target===this)closeModal()">
        <div class="modal" role="dialog" aria-modal="true">
            <div class="modal-head">
                <h2 id="modalTitle"></h2>
                <button class="modal-close" onclick="closeModal()" aria-label="关闭">✕</button>
            </div>
            <div class="modal-meta" id="modalMeta"></div>
            <div class="modal-body" id="modalBody"></div>
        </div>
    </div>

    <footer class="page-footer">
        Generated at {generated_at} &middot; Source: Wall Street Journal
    </footer>

    <script>
        let lastFocus = null;

        function openModal(card) {{
            const mask = document.getElementById('modalMask');
            const detail = card.querySelector('.card-detail');
            document.getElementById('modalTitle').textContent = card.querySelector('.card-title').textContent;
            document.getElementById('modalMeta').innerHTML = card.querySelector('.card-meta').innerHTML;
            document.getElementById('modalBody').innerHTML = detail.innerHTML;
            mask.classList.add('open');
            document.body.style.overflow = 'hidden';
            lastFocus = card;
            mask.querySelector('.modal-close').focus();
        }}

        function closeModal() {{
            document.getElementById('modalMask').classList.remove('open');
            document.body.style.overflow = '';
            if (lastFocus) lastFocus.focus();
        }}

        document.addEventListener('keydown', e => {{ if (e.key === 'Escape') closeModal(); }});

        document.querySelectorAll('.card').forEach(card => {{
            card.addEventListener('click', e => {{
                if (e.target.closest('a')) return;
                openModal(card);
            }});
        }});

        document.querySelectorAll('.top5 a').forEach(link => {{
            link.addEventListener('click', e => {{
                e.preventDefault();
                const card = document.getElementById(link.dataset.card);
                if (card) {{
                    card.scrollIntoView({{behavior: 'smooth', block: 'center'}});
                    openModal(card);
                }}
            }});
        }});

        // 板块筛选
        document.querySelectorAll('.filter-btn').forEach(btn => {{
            btn.onclick = function () {{
                document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
                this.classList.add('active');
                applyFilter();
            }};
        }});

        function applyFilter() {{
            const active = document.querySelector('.filter-btn.active').dataset.filter;
            const q = document.querySelector('.search-box').value.toLowerCase();
            document.querySelectorAll('.card').forEach(c => {{
                const sectionMatch = (active === 'all' || c.dataset.section === active);
                const titleMatch = (!q || c.dataset.title.toLowerCase().includes(q));
                c.classList.toggle('hidden', !(sectionMatch && titleMatch));
            }});
        }}

        function filterSearch(q) {{ applyFilter(); }}
    </script>
</body>
</html>'''


def generate_index(articles, date_str, docs_dir=None):
    """门户首页：今日简报入口 + 最近各期入口（扫描 docs 目录）"""
    from pathlib import Path

    docs = Path(docs_dir) if docs_dir else Path.home() / 'wsj-briefing' / 'docs'
    pages = []
    try:
        candidates = sorted(docs.glob('wsj-????-??-??.html'), reverse=True)[:40]
    except OSError:
        candidates = []
    for p in candidates:
        m = re.fullmatch(r'wsj-(\d{4}-\d{2}-\d{2})\.html', p.name)
        if not m:
            continue
        try:
            n = p.read_text(encoding='utf-8', errors='ignore').count('<article class="card"')
        except OSError:
            continue
        pages.append((m.group(1), n))

    def weekday_cn(d):
        try:
            wd = datetime.strptime(d, '%Y-%m-%d').weekday()
            return '一二三四五六日'[wd]
        except Exception:
            return ''

    hero = pages[0] if pages else (date_str, len(articles))
    rest = pages[1:]

    hero_html = f'''
    <a class="hero" href="wsj-{hero[0]}.html">
      <span class="hero-kicker">最新一期 · {hero[0]} 周{weekday_cn(hero[0])}</span>
      <h2>WSJ 日报 · {hero[1]} 篇</h2>
      <p>卡片式阅读：封面、导语、要点与原文，点击即可展开。</p>
      <span class="hero-cta">打开今日简报 →</span>
    </a>'''

    cards_html = ''
    if rest:
        cards_html = '<h3 class="section-title">往期简报</h3><div class="grid">' + ''.join(
            f'<a class="ed" href="wsj-{d}.html">'
            f'<strong>{d}</strong>'
            f'<span>周{weekday_cn(d)} · {n} 篇</span>'
            f'</a>' for d, n in rest
        ) + '</div>'

    return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>WSJ 日报 · 门户</title>
<style>
  *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: 'Helvetica Neue', Helvetica, Arial, sans-serif; background: #f0f2f5; color: #1a1a1a; line-height: 1.55; -webkit-font-smoothing: antialiased; }}
  .wrap {{ max-width: 900px; margin: 0 auto; padding: 28px 16px 48px; }}
  .brand {{ display: flex; align-items: baseline; gap: 10px; margin-bottom: 18px; }}
  .brand h1 {{ font-size: 24px; font-weight: 800; color: #c41e3a; letter-spacing: -0.3px; }}
  .brand h1 span {{ color: #1a1a1a; }}
  .brand p {{ font-size: 12px; color: #999; }}
  .hero {{ display: block; text-decoration: none; background: #fff; border-radius: 12px; padding: 22px; box-shadow: 0 1px 4px rgba(0,0,0,.07); border-left: 5px solid #c41e3a; margin-bottom: 22px; }}
  .hero:hover {{ box-shadow: 0 8px 24px rgba(0,0,0,.12); }}
  .hero-kicker {{ font-size: 12px; color: #999; letter-spacing: .5px; }}
  .hero h2 {{ font-size: 22px; margin: 6px 0 6px; color: #1a1a1a; }}
  .hero p {{ font-size: 13.5px; color: #666; margin-bottom: 12px; }}
  .hero-cta {{ display: inline-block; font-size: 13px; font-weight: 700; color: #c41e3a; }}
  .section-title {{ font-size: 13px; color: #999; text-transform: uppercase; letter-spacing: 1px; margin: 6px 0 10px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 10px; }}
  .ed {{ display: flex; flex-direction: column; gap: 3px; background: #fff; border-radius: 9px; padding: 12px 13px; text-decoration: none; color: #1a1a1a; box-shadow: 0 1px 3px rgba(0,0,0,.06); border: 1px solid transparent; }}
  .ed:hover {{ border-color: #c41e3a; }}
  .ed strong {{ font-size: 14px; font-weight: 700; }}
  .ed span {{ font-size: 11.5px; color: #999; }}
  footer {{ margin-top: 28px; font-size: 11px; color: #aaa; text-align: center; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="brand"><h1>WSJ <span>日报</span></h1><p>个人阅读门户</p></div>
  {hero_html}
  {cards_html}
  <footer>共 {len(pages)} 期 · 每日 04:00 自动更新</footer>
</div>
</body>
</html>'''
