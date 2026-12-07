import websockets
import asyncio

async def _ws_recv_timeout(ws, timeout=30):
    """WebSocket recv with timeout protection"""
    try:
        return await asyncio.wait_for(ws.recv(), timeout=timeout)
    except asyncio.TimeoutError:
        raise TimeoutError(f"ws.recv() timed out after {timeout}s")
#!/usr/bin/env python3
"""
WSJ Briefing 远程采集模块（v3 - autocli read 版）
在Mac Mini上通过SSH执行
1. cn.wsj.com 首页 → autocli read 提取文章链接+标题
2. RSS 4板块 → urllib 抓取
3. 每篇文章全文 → autocli read（cn+英文均绕过paywall）
4. og:image 配图 → 轻量HTTP请求提取meta标签
"""
import json, re, time, urllib.request, urllib.error, os
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

SH_TZ = timezone(timedelta(hours=8))


def refresh_wsj_cookies():
    """Extract wsj.com cookies from Chrome's SQLite database with AES decryption.
    Must be called while Chrome is running and user is logged in to wsj.com.
    Returns number of cookies saved."""
    import subprocess, sqlite3, shutil
    from Crypto.Cipher import AES
    from Crypto.Protocol.KDF import PBKDF2
    from Crypto.Util.Padding import unpad

    # Get Chrome Safe Storage key from keychain
    cmd = (
        'security unlock-keychain -p "1024" /Users/zzm/Library/Keychains/login.keychain-db && '
        'security -q find-generic-password -w -a Chrome -s "Chrome Safe Storage"'
    )
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    key = r.stdout.strip()
    if not key:
        print("  WARNING: Could not get Chrome key for cookie decryption")
        return 0

    # Derive AES key
    derived_key = PBKDF2(key, b"saltysalt", dkLen=16, count=1003)

    # Copy cookies db + WAL + SHM (Chrome v151 uses WAL mode)
    src_dir = os.path.expanduser("~/Library/Application Support/Google/Chrome/Default")
    src = os.path.join(src_dir, "Cookies")
    if not os.path.exists(src):
        print("  WARNING: Chrome cookies db not found")
        return 0
    import tempfile
    tmp_dir = tempfile.mkdtemp()
    for suffix in ["", "-wal", "-shm"]:
        s = os.path.join(src_dir, "Cookies" + suffix)
        if os.path.exists(s):
            shutil.copy2(s, os.path.join(tmp_dir, "Cookies" + suffix))
    tmp = os.path.join(tmp_dir, "Cookies")
    os.chmod(tmp, 0o644)

    conn = sqlite3.connect(f"file:{tmp}?mode=ro&immutable=1", uri=True)
    c = conn.cursor()
    rows = c.execute(
        "SELECT host_key, name, value, encrypted_value, path, is_secure, is_httponly "
        "FROM cookies WHERE host_key LIKE '%wsj.com%' OR host_key LIKE '%dowjones%'"
    ).fetchall()
    conn.close()
    shutil.rmtree(tmp_dir)

    cookies = []
    ok = 0
    for host, name, value, enc_value, path, is_secure, is_httponly in rows:
        cv = value
        if not cv and enc_value:
            enc_data = enc_value[3:] if enc_value[:3] == b"v10" else enc_value
            try:
                cipher = AES.new(derived_key, AES.MODE_CBC, IV=b" " * 16)
                decrypted = unpad(cipher.decrypt(enc_data), AES.block_size)
                # Skip first 32 bytes (SHA256 integrity hash, Chrome v10+ on macOS)
                if len(decrypted) > 32:
                    cv = decrypted[32:].decode("utf-8")
                else:
                    cv = decrypted.decode("utf-8")
                ok += 1
            except:
                cv = ""
        cookies.append({
            "name": name, "value": cv, "domain": host, "path": path,
            "secure": bool(is_secure), "httponly": bool(is_httponly)
        })

    out_path = os.path.expanduser("~/.wsj_cookies.json")
    with open(out_path, "w") as f:
        json.dump(cookies, f)
    print(f"  WSJ cookies: {ok}/{len(rows)} decrypted and saved")
    return ok
IMAGE_CACHE_FILE = Path.home() / "wsj-briefing/image_cache.json"
SEEN_URLS_FILE = Path.home() / "wsj-briefing/seen_urls.json"
# 过去 N 天已发过的文章不再重复收录
DEDUP_DAYS = 7
MAX_ARTICLE_AGE_DAYS = 2  # 只保留2天内发布的文章
AUTOCLI = "/usr/local/bin/autocli"

# Google News RSS for WSJ articles (WSJ's own RSS feeds are all dead: 401/403/404)
# Google News links redirect to wsj.com — we use them directly as article URLs
RSS_FEEDS = [
    ("💻 Tech",    "https://feeds.content.dowjones.io/public/rss/RSSWSJD"),
    ("📈 Markets", "https://feeds.content.dowjones.io/public/rss/RSSMarketsMain"),
    ("🌍 World",   "https://feeds.content.dowjones.io/public/rss/RSSWorldNews"),
    ("🏢 Business", "https://feeds.content.dowjones.io/public/rss/RSSOpinion"),
]
ARTICLES_PER_SECTION = 10
CN_ARTICLES_LIMIT = 60


# ── autocli read 封装 ─────────────────────────────────
import subprocess

def autocli_read(url, timeout=30):
    """调用 autocli read，返回 markdown 内容或 None"""
    try:
        r = subprocess.run(
            [AUTOCLI, "read", url, "-f", "md"],
            capture_output=True, text=True, timeout=timeout
        )
        if r.returncode == 0 and len(r.stdout) > 100:
            return r.stdout
    except subprocess.TimeoutExpired:
        print(f"    [autocli超时] {url[:60]}")
    except Exception as e:
        print(f"    [autocli异常] {e}")
    return None

def pw_fetch_homepage(url, timeout=30):
    """用 Playwright 抓取页面，返回 (text, html)
    Stealth mode: realistic UA, viewport, locale, extra headers, script injection
    to bypass DataDome CAPTCHA on cn.wsj.com"""
    import asyncio
    from playwright.async_api import async_playwright
    
    async def _fetch():
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, channel="chrome")
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                viewport={"width": 1920, "height": 1080},
                locale="zh-CN",
                extra_http_headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                    "Accept-Encoding": "gzip, deflate, br",
                    "DNT": "1",
                    "Connection": "keep-alive",
                    "Upgrade-Insecure-Requests": "1",
                }
            )
            # Inject stealth script to hide automation signals
            await context.add_init_script("""
                // Hide webdriver flag
                Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                // Mock plugins
                Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
                // Mock languages
                Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh', 'en']});
                // Override Chrome runtime
                window.chrome = { runtime: {} };
                // Mock permissions
                const originalQuery = window.navigator.permissions.query;
                window.navigator.permissions.query = (parameters) => (
                    parameters.name === 'notifications' ?
                        Promise.resolve({ state: Notification.permission }) :
                        originalQuery(parameters)
                );
            """)
            page = await context.new_page()
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout*1000)
                if not resp or resp.status != 200:
                    print(f"    [pw状态] {resp.status if resp else 'None'} for {url[:50]}")
                    await browser.close()
                    return None, None
                await page.wait_for_timeout(1000)
                text = await page.inner_text("body")
                html = await page.content()
                return text, html
            except Exception as e:
                print(f"    [pw错误] {e}")
                return None, None
            finally:
                await browser.close()
    
    return asyncio.run(_fetch())


def pw_fetch_og_image(url, timeout=15):
    """用 Playwright 提取 og:image（单篇，HTTP 请求被 wsj.com 401 挡掉）"""
    import asyncio
    from playwright.async_api import async_playwright
    
    async def _fetch():
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, channel="chrome")
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                viewport={"width": 1920, "height": 1080},
                extra_http_headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                }
            )
            page = await context.new_page()
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout*1000)
                if not resp:
                    await browser.close()
                    return ""
                await page.wait_for_timeout(2000)
                html = await page.content()
                import re
                # og:image
                m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
                if not m:
                    m = re.search(r'content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', html, re.I)
                if not m:
                    m = re.search(r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
                if m:
                    img = m.group(1)
                    if "/social" in img:
                        img = img.replace("/social", "/large")
                    return img
                return ""
            except Exception as e:
                return ""
            finally:
                await browser.close()
    
    return asyncio.run(_fetch())


def pw_batch_og_images(urls, timeout=15):
    """批量用 Playwright 提取 og:image（一个 browser session 处理所有 URL）
    返回 {url: image_url} 字典
    策略：先试原始URL（带cookies）→ 401则试cn.wsj.com对应slug → 最后试文章URL的hash查wsj图片CDN"""
    import asyncio, json as _json, os as _os
    from playwright.async_api import async_playwright
    import re as _re

    # Load wsj.com cookies from Chrome (if available)
    wsj_cookies = []
    cookie_file = _os.path.expanduser("~/.wsj_cookies.json")
    if _os.path.exists(cookie_file):
        try:
            with open(cookie_file) as f:
                raw_cookies = _json.load(f)
            for c in raw_cookies:
                if c.get("value"):
                    wsj_cookies.append({
                        "name": c["name"],
                        "value": c["value"],
                        "domain": c.get("domain", ".wsj.com"),
                        "path": c.get("path", "/"),
                        "secure": c.get("secure", False),
                        "httpOnly": c.get("httponly", False),
                    })
        except:
            pass

    async def _batch():
        results = {}
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, channel="chrome")
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                viewport={"width": 1920, "height": 1080},
                extra_http_headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                }
            )
            # Inject wsj.com cookies
            if wsj_cookies:
                await context.add_cookies(wsj_cookies)
                print(f"  Loaded {len(wsj_cookies)} wsj cookies for og:image extraction")
            page = await context.new_page()
            for url in urls:
                try:
                    resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout*1000)
                    if not resp:
                        results[url] = ""
                        continue
                    await page.wait_for_timeout(2000)
                    html = await page.content()
                    
                    # If 401, try cn.wsj.com equivalent
                    if resp.status == 401 and "wsj.com" in url:
                        # Extract slug from wsj.com URL
                        slug = ""
                        if "/articles/" in url:
                            slug = url.split("/articles/")[-1]
                        elif "/politics/" in url or "/economy/" in url or "/world/" in url or "/business/" in url or "/tech/" in url or "/markets/" in url:
                            parts = url.split("/")
                            slug = parts[-1] if parts else ""
                        
                        if slug:
                            cn_url = f"https://cn.wsj.com/articles/{slug}"
                            try:
                                resp2 = await page.goto(cn_url, wait_until="domcontentloaded", timeout=timeout*1000)
                                if resp2 and resp2.status == 200:
                                    await page.wait_for_timeout(2000)
                                    html = await page.content()
                            except:
                                pass
                    
                    # Extract og:image
                    m = _re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html, _re.I)
                    if not m:
                        m = _re.search(r'content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', html, _re.I)
                    if not m:
                        m = _re.search(r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']', html, _re.I)
                    if m:
                        img = m.group(1)
                        if "/social" in img:
                            img = img.replace("/social", "/large")
                        results[url] = img
                    else:
                        # Last resort: look for any wsj image CDN URLs in HTML
                        wsj_imgs = _re.findall(r'https://images\.wsj\.net/im-\d+[^"\'<>\s]*', html)
                        if wsj_imgs:
                            results[url] = wsj_imgs[0]
                        else:
                            results[url] = ""
                except Exception:
                    results[url] = ""
            await browser.close()
        return results

    return asyncio.run(_batch())


def extract_lead(cleaned_text):
    """从清洗后的文本提取导语（第一段有意义的段落）和摘要正文。
    跳过时间戳、作者、版权信息等元数据。
    """
    if not cleaned_text:
        return "", ""
    
    # 清洗时间戳前缀
    # autocli 格式: "Updated Jan. 28, 2025 12:44 pm ETDeepSeek has..."
    # 或 " 2026年7月17日 16:52 CST中国领导人..."
    tz_list = r'(?:ET|EST|EDT|CST|CDT|PST|PDT|MST|MDT|GMT|UTC|BST|CET|IST|HKT|JST|KST|SGT|AEST|ACST)'
    cleaned = re.sub(r'^\s*Updated \w+\.? \d{1,2},? \d{4} \d{1,2}:\d{2} [ap]m ' + tz_list, '', cleaned_text)
    cleaned = re.sub(r'^\s*\d{4}年\d{1,2}月\d{1,2}日\s+\d{1,2}:\d{2}\s+' + tz_list, '', cleaned)
    cleaned = re.sub(r'^\s*\w+\.? \d{1,2},? \d{4} \d{1,2}:\d{2} [ap]m ' + tz_list, '', cleaned)
    cleaned = re.sub(r'^\s*\d{1,2}:\d{2} [ap]m ' + tz_list, '', cleaned)
    
    # 清洗 cn.wsj.com 页面导航文字
    cleaned = re.sub(r'中文 英文\(附音频\) 中英对照 分享给朋友免费阅读', '', cleaned)
    cleaned = re.sub(r'中文 英文.*?免费阅读', '', cleaned)
    # 清洗 wsj.com 页面导航文字
    cleaned = re.sub(r'Gift unlocked article Listen \(\d+ min\)', '', cleaned)
    cleaned = re.sub(r'Listen \(\d+ min\)', '', cleaned)
    cleaned = re.sub(r'Gift unlocked article', '', cleaned)
    
    # 按双换行或段落分割
    paragraphs = re.split(r'\n\n+', cleaned)
    paragraphs = [p.strip() for p in paragraphs if p.strip()]
    
    lead = ""
    body = ""
    found_lead = False
    
    # 跳过面包屑导航（包含 ?mod=breadcrumb 或数字列表链接）
    for i, p in enumerate(paragraphs):
        if len(p) < 30:
            continue
        
        # 跳过面包屑
        if '?mod=breadcrumb' in p or 'mod=breadcrumb' in p:
            continue
        if re.match(r'^\d+\.\s+\[', p):  # "1.  [链接]"
            continue
        # 跳过作者行（By xxx Aug. 12, 2026）— 放宽长度限制
        if re.match(r'^By\s+\w+', p) and len(p) < 200:
            continue
        # 跳过纯导航行
        if re.search(r'中文.*英文.*免费阅读', p) or 'Gift unlocked' in p or 'Listen (' in p:
            continue
        # 跳过广告行
        if 'Advertisement' in p and len(p) < 100:
            continue
        # 跳过 cn.wsj.com 导航行
        if '分享给朋友' in p and len(p) < 100:
            continue
        
        if not found_lead:
            lead = p[:500]
            # 文本级清洗：删除残留的导航文字片段
            lead = re.sub(r'中文 英文\(附音频\) 中英对照 分享给朋友免费阅读', '', lead)
            lead = re.sub(r'中文 英文.*?免费阅读', '', lead)
            lead = re.sub(r'分享给朋友免费阅读', '', lead)
            lead = re.sub(r'Gift unlocked article Listen \(\d+ min\)', '', lead)
            lead = re.sub(r'Listen \(\d+ \w+\)', '', lead)
            lead = re.sub(r'Gift unlocked article', '', lead)
            lead = re.sub(r'Advertisement', '', lead)
            # 删除作者行前缀（By xxx Aug. 12, 2026 ... ET/ CST ...）
            lead = re.sub(r'^By\s+[\w\s,\.]+(?:Aug\.|Jan\.|Feb\.|Mar\.|Apr\.|May|Jun\.|Jul\.|Aug\.|Sep\.|Oct\.|Nov\.|Dec\.)\s+\d{1,2},?\s*\d{4}\s+\d{1,2}:\d{2}\s*[ap]m\s*(?:ET|CST|EST|PST|PDT|GMT|BST|CET|HKT|JST|KST|SGT|AEST|ACST)?\s*\d*\s*', '', lead)
            lead = re.sub(r'^[\w\s/]+(?:\d{4}年\d{1,2}月\d{1,2}日\s+\d{1,2}:\d{2}\s*(?:CST|ET|EST|EDT|PST|PDT|GMT|UTC|BST|CET|HKT|JST|KST|SGT|AEST|ACST))\s*', '', lead)
            # 删除图片来源
            lead = re.sub(r'图片来源：[^\s]+', '', lead)
            # 删除 "要点速览"
            lead = re.sub(r'要点速览\s*', '', lead)
            lead = lead.strip()
            if not lead or len(lead) < 30:
                continue
            found_lead = True
            if i + 1 < len(paragraphs):
                body_parts = paragraphs[i+1:]
                body = "\n\n".join(body_parts)[:3000]
            break
    
    if not lead and paragraphs:
        lead = paragraphs[0][:500]
    
    return lead, body


def clean_summary(text, max_len=500):
    """清洗autocli返回的正文，生成干净的摘要"""
    if not text:
        return ""
    # 1. 去掉markdown图片：![alt](url)
    text = re.sub(r'!\[[^\]]*\]\([^\)]+\)', '', text)
    # 2. 去掉markdown链接：[text](url) → text
    text = re.sub(r'\[([^\]]+)\]\([^\)]+\)', r'\1', text)
    # 3. 去掉日期前缀（如"2026年7月24日 10:10 CST"）
    text = re.sub(r'^\d{4}年\d{1,2}月\d{1,2}日\s+\d{1,2}:\d{2}\s+(CST|GMT|EST|PST|UTC)\s*', '', text)
    # 4. 逐行清洗
    lines = text.split('\n')
    cleaned_lines = []
    for line in lines:
        stripped = line.strip()
        # 跳过空行和极短行
        if len(stripped) < 5:
            continue
        # 跳过面包屑导航（数字+链接 或 数字+纯文本分类名）
        if re.match(r'^\d+\.\s+\[', stripped) or re.match(r'^\d+\.\s+[^\.\!\"\'\d].{0,10}$', stripped):
            continue
        # 跳过##标题行
        if stripped.startswith('## ') or stripped.startswith('# '):
            continue
        # 跳过独立的日期行（纯日期+时间）
        if re.match(r'^\d{4}年\d{1,2}月\d{1,2}日\s+\d{1,2}:\d{2}\s*(CST|GMT|EST|PST|UTC)?\s*$', stripped):
            continue
        # 跳过作者署名行（纯名字，无动词，很短）
        if len(stripped) < 20 and not any(c in stripped for c in ['。', '，', '.', ',', '！', '？']):
            continue
        # 跳过版权行
        if 'Copyright ©' in stripped or 'Dow Jones' in stripped:
            continue
        cleaned_lines.append(stripped)
    # 5. 合并为一段
    text = ' '.join(cleaned_lines)
    # 6. 压缩多余空格
    text = re.sub(r'\s+', ' ', text).strip()
    # 7. 在句子边界截断（不要断在词中间）
    if len(text) > max_len:
        truncated = text[:max_len]
        for sep in ['。', '，', '.', ',', '；', ';']:
            idx = truncated.rfind(sep)
            if idx > max_len // 2:
                truncated = truncated[:idx+1]
                break
        text = truncated
    return text


# ── cn.wsj.com 首页抓取 ──────────────────────────────
def normalize_url(url):
    """去除mod参数和尾部标点"""
    url = url.split("?")[0].rstrip(".,;])")
    return url


def scrape_cn_homepage_cdp(limit=30):
    """通过CDP WebSocket直接在cn.wsj.com tab上提取文章"""
    import asyncio, websockets, json as _json
    import requests as _requests
    print("  抓取 cn.wsj.com 首页 (CDP WebSocket)...")
    
    async def _scrape():
        # 找到cn.wsj.com tab
        try:
            tabs = json.loads(_requests.get("http://127.0.0.1:9222/json", timeout=5).text)
        except:
            print("  CDP不可用")
            return []
        
        cn_tab = None
        for t in tabs:
            if t.get("type") == "page" and "cn.wsj.com" in (t.get("url") or ""):
                cn_tab = t
                break
        
        if not cn_tab:
            # 没有cn.wsj.com tab，创建一个
            print("  没有cn.wsj.com tab，尝试在新tab打开...")
            try:
                _requests.put("http://127.0.0.1:9222/json/new?https://cn.wsj.com/", timeout=10)
                await asyncio.sleep(3)
                tabs = json.loads(_requests.get("http://127.0.0.1:9222/json", timeout=5).text)
                for t in tabs:
                    if t.get("type") == "page" and "cn.wsj.com" in (t.get("url") or ""):
                        cn_tab = t
                        break
            except:
                pass
        
        if not cn_tab:
            print("  无法获取cn.wsj.com tab")
            return []
        
        ws_url = cn_tab["webSocketDebuggerUrl"]
        
        try:
            async with websockets.connect(ws_url, max_size=10*1024*1024) as ws:
                msg_id = 1
                
                # 1. 导航到首页
                print("  导航到 cn.wsj.com 首页...")
                await ws.send(json.dumps({"id": msg_id, "method": "Page.navigate", "params": {"url": "https://cn.wsj.com/"}}))
                resp = json.loads(await _ws_recv_timeout(ws))
                msg_id += 1
                
                # 2. 等待JS渲染（轮询body大小）
                for wait in range(15):
                    await asyncio.sleep(2)
                    js = "document.body ? document.body.innerHTML.length : 0"
                    await ws.send(json.dumps({"id": msg_id, "method": "Runtime.evaluate", "params": {"expression": js, "returnByValue": True}}))
                    resp = json.loads(await _ws_recv_timeout(ws))
                    msg_id += 1
                    size = resp.get("result", {}).get("result", {}).get("value", 0)
                    if size > 10000:
                        print(f"  首页渲染完成 ({wait*2+2}s, {size} bytes)")
                        break
                
                # 3. 提取文章
                js_scrape = """
                (() => {
                    const articles = [];
                    const seen = new Set();
                    const nav_words = new Set([
                        "订阅", "登录", "华尔街日报", "简体版", "更多", "首页",
                        "国际", "中国", "金融市场", "经济", "商业", "科技",
                        "生活与理财", "专栏与观点", "视频", "专题报道", "广告", "独家报道"
                    ]);
                    
                    const links = document.querySelectorAll('a');
                    for (const link of links) {
                        const href = link.href || '';
                        if (href.indexOf('/articles/') === -1) continue;
                        
                        const url = href.split('?')[0].replace(/[.,;\\)\\]]+$/, '');
                        if (seen.has(url)) continue;
                        seen.add(url);
                        
                        // 提取标题
                        let title = "";
                        const img = link.querySelector("img");
                        // 优先用img.alt（标题更可靠）
                        if (img && img.alt && img.alt.length >= 4 && img.alt.length <= 100) {
                            title = img.alt.replace(/^Image thumbnail for article titled\\s*/i, "");
                        }
                        // textContent如果过长(>50字)可能是导语不是标题
                        if (!title || title.length < 4) {
                            var tc = (link.textContent || "").trim();
                            if (tc.length >= 4 && tc.length <= 100) {
                                title = tc;
                            }
                        }
                        if (!title || title.length < 4) {
                            let p = link.parentElement;
                            for (let depth = 0; depth < 3 && p && (!title || title.length < 4); depth++) {
                                const elems = p.querySelectorAll("span, h1, h2, h3, h4, p");
                                for (const s of elems) {
                                    if (s === link) continue;
                                    // 排除属于其他文章链接的元素（防止URL-标题错配）
                                    if (s.closest("a") && s.closest("a") !== link) continue;
                                    const t = s.textContent.trim();
                                    if (t.length >= 6 && t.length <= 100 && !nav_words.has(t) && !t.startsWith(".css")) {
                                        title = t;
                                        break;
                                    }
                                }
                                p = p.parentElement;
                            }
                        }

                        // 过滤CSS垃圾
                        if (!title || title.length < 4) continue;
                        if (title.startsWith('.css-') || title.startsWith('{') || title.startsWith('@')) continue;
                        if (nav_words.has(title)) continue;
                        if (/^\\d+px/.test(title)) continue;
                        
                        // 提取图片
                        let imgSrc = '';
                        if (img) {
                            imgSrc = img.src || img.getAttribute('data-src') || '';
                            if (imgSrc && imgSrc.indexOf('images.wsj.net') === -1 && imgSrc.indexOf('wsj.net') === -1) {
                                imgSrc = '';
                            }
                        }
                        // 也检查父元素是否有图片
                        if (!imgSrc) {
                            const parentImg = link.parentElement && link.parentElement.querySelector('img');
                            if (parentImg) {
                                const pSrc = parentImg.src || '';
                                if (pSrc.indexOf('wsj.net') !== -1) imgSrc = pSrc;
                            }
                        }
                        
                        // 提取摘要
                        let summary = '';
                        const parent = link.parentElement;
                        if (parent) {
                            const p = parent.querySelector('p');
                            if (p) summary = p.textContent.trim();
                        }
                        
                        articles.push({
                            url: url,
                            title: title,
                            image: imgSrc,
                            summary: summary
                        });
                    }
                    return JSON.stringify(articles);
                })()
                """
                await ws.send(json.dumps({"id": msg_id, "method": "Runtime.evaluate", "params": {"expression": js_scrape, "returnByValue": True}}))
                resp = json.loads(await _ws_recv_timeout(ws))
                msg_id += 1
                
                result = resp.get("result", {}).get("result", {}).get("value", "[]")
                articles = json.loads(result)
                
                # 去重和过滤
                seen_urls = set()
                clean = []
                for a in articles:
                    url = a.get("url", "")
                    title = a.get("title", "")
                    if url in seen_urls:
                        continue
                    # 过滤CSS垃圾
                    if title.startswith(".css-") or title.startswith("{") or title.startswith("@media"):
                        continue
                    if len(title) < 4 or len(title) > 200:
                        continue
                    seen_urls.add(url)
                    a["source"] = "cn_home"
                    a["section"] = "🇨🇳 中文版"
                    clean.append(a)
                
                _img_count = sum(1 for a in clean if a.get("image"))
                print(f"  cn.wsj.com 首页: {len(clean)} 篇（{_img_count} 篇有图）")
                
                # 3b. 导航到各分类页抓更多文章
                cn_categories = [
                    ("科技", "https://cn.wsj.com/zh-hans/news/technology"),
                    ("中国", "https://cn.wsj.com/zh-hans/news/china"),
                    ("商业", "https://cn.wsj.com/zh-hans/news/business"),
                    ("经济", "https://cn.wsj.com/zh-hans/news/economy"),
                    ("国际", "https://cn.wsj.com/zh-hans/news/world"),
                ]
                for cat_name, cat_url in cn_categories:
                    print(f"  导航到{cat_name}分类页: {cat_url}")
                    await ws.send(json.dumps({"id": msg_id, "method": "Page.navigate", "params": {"url": cat_url}}))
                    resp = json.loads(await _ws_recv_timeout(ws))
                    msg_id += 1
                    
                    for wait2 in range(10):
                        await asyncio.sleep(2)
                        js2 = "document.body ? document.body.innerHTML.length : 0"
                        await ws.send(json.dumps({"id": msg_id, "method": "Runtime.evaluate", "params": {"expression": js2, "returnByValue": True}}))
                        resp = json.loads(await _ws_recv_timeout(ws))
                        msg_id += 1
                        size2 = resp.get("result", {}).get("result", {}).get("value", 0)
                        if size2 > 10000:
                            break
                
                await ws.send(json.dumps({"id": msg_id, "method": "Runtime.evaluate", "params": {"expression": js_scrape, "returnByValue": True}}))
                resp = json.loads(await _ws_recv_timeout(ws))
                msg_id += 1
                
                result2 = resp.get("result", {}).get("result", {}).get("value", "[]")
                if isinstance(result2, str):
                    articles2 = json.loads(result2)
                    existing_urls = set(a.get("url","") for a in clean)
                    tech_added = 0
                    for a in articles2:
                        url = a.get("url", "")
                        title = a.get("title", "")
                        if url in existing_urls:
                            continue
                        if title.startswith(".css-") or title.startswith("{") or title.startswith("@media"):
                            continue
                        if len(title) < 4 or len(title) > 200:
                            continue
                        existing_urls.add(url)
                        a["source"] = "cn_home"
                        a["section"] = "🇨🇳 中文版"
                        clean.append(a)
                        tech_added += 1
                    print(f"  {cat_name}页新增: {tech_added} 篇")
                
                _img_count2 = sum(1 for a in clean if a.get("image"))
                print(f"  cn.wsj.com 总计: {len(clean)} 篇（{_img_count2} 篇有图）")
                return clean[:limit]
        
        except Exception as e:
            print(f"  [CDP错误] {e}")
            return []
    
    return asyncio.run(_scrape())


# ── Cookie 加载 ──────────────────────────────────────
def _load_wsj_cookies():
    """Load wsj.com cookies from ~/.wsj_cookies.json for Playwright injection."""
    try:
        cookie_file = os.path.expanduser("~/.wsj_cookies.json")
        with open(cookie_file) as f:
            raw = json.load(f)
        cookies = []
        for c in raw:
            if c.get("value"):
                cookies.append({
                    "name": c["name"], "value": c["value"],
                    "domain": c.get("domain", ".wsj.com"),
                    "path": c.get("path", "/"),
                    "secure": c.get("secure", False),
                    "httpOnly": c.get("httponly", False),
                })
        return cookies
    except Exception:
        return []


# ── Playwright + cookies 批量正文抓取 ──────────────────
def _pw_fetch_fulltext_batch(url_pairs, cookies=None, timeout=30):
    """用 Playwright + cookies 并发抓取文章正文。
    url_pairs: [(art, url), ...] — 只用 url
    返回 [(text, html, og_image), ...]
    """
    import asyncio
    from playwright.async_api import async_playwright
    
    async def _batch():
        results = [("", "", "", "", "", "", "")] * len(url_pairs)
        
        async def _fetch_one(idx, url, context):
            try:
                page = await context.new_page()
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout*1000)
                await page.wait_for_timeout(2000)
                status = resp.status if resp else 0
                html = await page.content()
                
                # 提取正文
                text = ""
                article_match = re.search(r'<article[^>]*>(.*?)</article>', html, re.DOTALL)
                if article_match:
                    article_text = re.sub(r'<[^>]+>', ' ', article_match.group(1))
                    article_text = re.sub(r'\s+', ' ', article_text).strip()
                    if len(article_text) > 200 and "dd=" not in article_text[:100]:
                        text = article_text
                
                if not text:
                    paragraphs = re.findall(r'<p[^>]*>(.*?)</p>', html, re.DOTALL)
                    p_text = " ".join(re.sub(r'<[^>]+>', '', p) for p in paragraphs)
                    p_text = re.sub(r'\s+', ' ', p_text).strip()
                    if len(p_text) > 200 and "dd=" not in p_text[:100]:
                        text = p_text
                
                # v37o: 同时采集 og:image(缩略图) + figure img(高清图) + figcaption
                # og:image — 用于首页缩略图（小，省流量）
                og_m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
                if not og_m:
                    og_m = re.search(r'content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', html, re.I)
                og_image = og_m.group(1) if og_m else ""
                # figure img — 用于展开后的高清大图
                figure_m = re.search(r'<figure[^>]*>.*?<img[^>]*src=["\']([^"\']+)["\']', html, re.S | re.I)
                image_hd = figure_m.group(1).replace('&amp;', '&') if figure_m else ""
                # figcaption — 图片说明
                figcap_m = re.search(r'<figcaption[^>]*>(.*?)</figcaption>', html, re.S | re.I)
                image_caption = ""
                if figcap_m:
                    image_caption = re.sub(r'<[^>]+>', '', figcap_m.group(1)).strip()
                
                # 提取 dek（文章自带的副标题/导语）
                dek = ""
                # wsj.com: <h2 data-testid="dek-block">...</h2>
                dek_m = re.search(r'<h2[^>]*data-testid="dek-block"[^>]*>(.*?)</h2>', html, re.DOTALL)
                if not dek_m:
                    # cn.wsj.com: 可能用 <p class="dek"> 或 meta description
                    dek_m = re.search(r'<p[^>]*class="[^"]*dek[^"]*"[^>]*>(.*?)</p>', html, re.DOTALL)
                if not dek_m:
                    # fallback: og:description meta tag
                    dek_m = re.search(r'<meta[^>]+property="og:description"[^>]+content="([^"]+)"', html, re.I)
                if dek_m:
                    dek = re.sub(r'<[^>]+>', '', dek_m.group(1)).strip()
                
                # 提取发布时间 (article:published_time 或 datePublished)
                pub_time = ""
                pt_m = re.search(r'<meta[^>]+property="article:published_time"[^>]+content="([^"]+)"', html, re.I)
                if not pt_m:
                    pt_m = re.search(r'<meta[^>]+name="article:published_time"[^>]+content="([^"]+)"', html, re.I)
                if not pt_m:
                    pt_m = re.search(r'"datePublished"\s*:\s*"([^"]+)"', html)
                if not pt_m:
                    pt_m = re.search(r'<meta[^>]+name="publish.date"[^>]+content="([^"]+)"', html, re.I)
                if not pt_m:
                    # cn.wsj.com: 从正文中提取日期 (如 "2026年7月24日 10:10 CST")
                    pt_m = re.search(r'(\d{4}年\d{1,2}月\d{1,2}日\s+\d{1,2}:\d{2}\s+(?:CST|GMT|EST|PST|UTC))', text[:500])
                if not pt_m:
                    # wsj.com: "Updated Aug. 21, 2026 10:00 am ET"
                    pt_m = re.search(r'(?:Updated\s+)?(\w+\.?\s+\d{1,2},?\s+\d{4}\s+\d{1,2}:\d{2}\s*[ap]m\s+(?:ET|CST|EST|PST|PDT|GMT|UTC))', text[:500])
                if pt_m:
                    pub_time = pt_m.group(1).strip()
                
                await page.close()
                results[idx] = (text, html, og_image, image_hd, dek, pub_time, image_caption)
                print(f"    [{status}] {url[-50:]}: {len(text)} chars og={'Y' if og_image else 'N'} dek={'Y' if dek else 'N'}")
            except Exception as e:
                print(f"    ERROR {url[-50:]}: {e}")
        
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, channel="chrome")
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                viewport={"width": 1920, "height": 1080},
            )
            if cookies:
                await context.add_cookies(cookies)
            
            sem = asyncio.Semaphore(5)
            async def _limited(idx, url):
                async with sem:
                    await _fetch_one(idx, url, context)
            
            await asyncio.gather(*[_limited(i, url) for i, (_, url) in enumerate(url_pairs)])
            await browser.close()
        
        return results
    
    return asyncio.run(_batch())


# ── autocli read 全文抓取 ────────────────────────────
def fetch_fulltext_batch(articles, timeout=30):
    """批量抓全文
    策略：
    - 先用 autocli（Chrome 扩展有登录态）
    - autocli 失败时，用 Playwright + cookies 抓取 wsj.com/cn.wsj.com 正文
    """
    print(f"  全文抓取 {len(articles)} 篇...")
    
    # 加载 wsj.com cookies
    wsj_cookies = _load_wsj_cookies()
    
    # 分两阶段：先 autocli 批量，失败的收集起来用 Playwright 批量
    pw_needed = []
    ok = 0
    
    for art in articles:
        url = art.get("url") or art.get("link", "")
        text = None
        html = None
        
        # autocli 太慢且经常超时，全部用 Playwright + cookies
        md = None
        if md:
            lines = md.split("\n")
            body_lines = []
            in_body = False
            for line in lines:
                if line.startswith("---") and not in_body:
                    in_body = True
                    continue
                if in_body:
                    body_lines.append(line)
            body = "\n".join(body_lines).strip()
            if len(body) > 200:
                text = body
                try:
                    import json
                    data = json.loads(md)
                    if data.get("textContent"):
                        text = data["textContent"]
                        if data.get("title"):
                            art["title"] = data["title"]
                except:
                    pass
        
        if text and len(text) > 200:
            # autocli 成功，直接处理
            art["fulltext"] = text[:4000]
            lead, remaining = extract_lead(text)
            art["lead"] = lead
            cleaned_body = clean_summary(remaining or text, max_len=1000)
            art["summary"] = cleaned_body
            ok += 1
        else:
            # autocli 失败，加入 Playwright 队列
            pw_needed.append(art)
    
    # Playwright + cookies 批量抓取
    if pw_needed:
        print(f"  autocli 成功 {ok}/{len(articles)}，Playwright+cookies 抓取 {len(pw_needed)} 篇...")
        pw_results = _pw_fetch_fulltext_batch(
            [(art, art.get("url") or art.get("link", "")) for art in pw_needed],
            cookies=wsj_cookies, timeout=timeout
        )
        for art, (text, html, og_image, image_hd, dek, pub_time, image_caption) in zip(pw_needed, pw_results):
            if text and len(text) > 200:
                art["fulltext"] = text[:4000]
                # 优先使用文章自带的 dek 作为导语
                if dek and len(dek) > 10:
                    art["lead"] = dek[:500]
                    art["lead_en"] = dek[:500]  # 保存英文原文供双语显示
                    _, remaining = extract_lead(text)
                else:
                    lead, remaining = extract_lead(text)
                    art["lead"] = lead
                    art["lead_en"] = lead  # fallback 正文首段也保存
                cleaned_body = clean_summary(remaining or text, max_len=1000)
                art["summary"] = cleaned_body
                ok += 1
            else:
                # Playwright 也失败，fallback 到 summary
                home_summary = art.get("summary", "")
                if home_summary and "dd=" not in home_summary and "captcha" not in home_summary.lower() and len(home_summary) > 50:
                    art["fulltext"] = home_summary
                    art["lead"] = home_summary[:200]
                    art["lead_en"] = home_summary[:200]  # 保存英文原文
                else:
                    title = art.get("title", "")
                    art["fulltext"] = title
                    art["lead"] = title
                ok += 1
            # v37o: og:image→缩略图, figure img→高清图, figcaption→说明
            if og_image:
                art["image_thumb"] = og_image  # 首页缩略图（小）
            if image_hd:
                art["image"] = image_hd  # 展开大图（高清）
            elif og_image and not art.get("image"):
                art["image"] = og_image  # fallback
            if image_caption:
                art["image_caption"] = image_caption
            # 用提取的发布时间补全（cn.wsj.com 首页文章无 published 字段）
            if pub_time and not art.get("published"):
                art["published"] = pub_time
    
    print(f"  全文完成: {ok}/{len(articles)}")
    return articles


# ── og:image HTTP 提取 ────────────────────────────────
def fetch_og_image(url):
    """用HTTP请求提取og:image，不依赖Playwright"""
    headers = {
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36',
        'Accept-Language': 'en,zh-CN;q=0.9',
        'Accept': 'text/html,application/xhtml+xml',
    }
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            # 只读前8KB就够了，og:image通常在head里
            html = r.read(8192).decode('utf-8', errors='ignore')
        m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
        if not m:
            m = re.search(r'content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', html, re.I)
        if not m:
            m = re.search(r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
        if m:
            img = m.group(1)
            if '/social' in img:
                img = img.replace('/social', '/large')
            return img
    except:
        pass
    return ''


# ── RSS 抓取 ─────────────────────────────────────────

def resolve_google_news_urls_batch(gn_urls, timeout=15):
    """Batch resolve Google News article URLs to wsj.com URLs using Playwright.
    One browser session for all URLs. Returns {gn_url: wsj_url} dict."""
    if not gn_urls:
        return {}
    import asyncio
    from playwright.async_api import async_playwright

    async def _batch():
        results = {}
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, channel="chrome")
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                viewport={"width": 1920, "height": 1080},
            )
            page = await context.new_page()
            for gn_url in gn_urls:
                try:
                    # Use networkidle first — Google News does client-side JS redirect
                    resp = await page.goto(gn_url, wait_until="domcontentloaded", timeout=timeout*1000)
                    # Wait for JS redirect — check URL every 2 seconds for up to 20s
                    final_url = gn_url
                    for _ in range(10):
                        await page.wait_for_timeout(2000)
                        current = page.url
                        if "wsj.com" in current:
                            final_url = current.split("?")[0]
                            break
                        # Also check if page has a wsj.com link (Google News interstitial)
                        if "news.google.com" in current:
                            try:
                                link = await page.evaluate("""() => {
                                    const a = document.querySelector('a[href*="wsj.com"]');
                                    return a ? a.href : '';
                                }""")
                                if link and "wsj.com" in link:
                                    final_url = link.split("?")[0]
                                    break
                            except:
                                pass
                    results[gn_url] = final_url
                except Exception:
                    results[gn_url] = gn_url
            await browser.close()
        return results
    return asyncio.run(_batch())


def resolve_google_news_url(gn_url, timeout=5):
    """Resolve a single Google News URL (wrapper for batch function)."""
    return resolve_google_news_urls_batch([gn_url], timeout=timeout).get(gn_url, gn_url)


def fetch_rss(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; RSS/2.0)"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
        root = ET.fromstring(raw)
        items = []
        for item in root.findall(".//item"):
            def t(tag):
                el = item.find(tag)
                return el.text.strip() if el is not None and el.text else ""
            # Clean title: Google News appends " - WSJ" etc.
            title = t("title")
            for suffix in [" - WSJ", " - Wall Street Journal", " - 华尔街日报"]:
                if title.endswith(suffix):
                    title = title[:-len(suffix)].strip()
            desc = re.sub(r"<[^>]+>", "", t("description"))
            link = t("link")
            if "?mod=" in link:
                link = link.split("?mod=")[0]
            media = item.find("{http://search.yahoo.com/mrss/}content")
            img_url = media.get("url") if media is not None else ""
            # Filter MarketWatch images
            if img_url and ("marketwatch.com" in img_url or "mktw.net" in img_url):
                img_url = ""
            # Google News links redirect to wsj.com when clicked — use directly
            items.append({
                "title": title, "link": link,
                "summary": desc[:300], "published": t("pubDate"),
                "image": img_url,
            })
        # Filter MarketWatch articles
        items = [i for i in items if "marketwatch.com" not in i["link"]]
        return items
    except Exception as e:
        print(f"  [RSS失败] {url}: {e}")
        return []


def collect_rss():
    result = []
    for section, rss_url in RSS_FEEDS:
        print(f"  RSS {section}...")
        items = fetch_rss(rss_url)
        seen = set()
        sec_arts = []
        for item in items:
            link = item["link"]
            if not link or link in seen:
                continue
            # Final MarketWatch filter (triple insurance)
            if "marketwatch.com" in link:
                continue
            seen.add(link)
            sec_arts.append({**item, "section": section, "source": "rss", "url": link})
        taken = sec_arts[:ARTICLES_PER_SECTION]
        result.extend(taken)
        print(f"    → {len(items)} 篇，取 {len(taken)} 篇")
    return result


# ── 配图缓存 ──────────────────────────────────────────
def load_image_cache():
    if IMAGE_CACHE_FILE.exists():
        try:
            return json.loads(IMAGE_CACHE_FILE.read_text())
        except:
            return {}
    return {}

def save_image_cache(cache):
    try:
        IMAGE_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False))
    except:
        pass


# ── 批量配图 ─────────────────────────────────────────
def enrich_images(articles):
    """对所有没配图的文章提取og:image
    策略：先解析Google News URL → 查缓存 → HTTP og:image → Playwright 批量 og:image"""
    cache = load_image_cache()
    count = 0
    
    # Step 1: Resolve Google News URLs to wsj.com URLs
    gn_articles = [a for a in articles if not a.get("image") and "news.google.com" in (a.get("url") or a.get("link", ""))]
    if gn_articles:
        gn_urls = [a.get("url") or a.get("link", "") for a in gn_articles]
        print(f"  解析Google News URL: {len(gn_urls)} 篇...")
        resolved = resolve_google_news_urls_batch(gn_urls, timeout=10)
        for art in gn_articles:
            gn_url = art.get("url") or art.get("link", "")
            wsj_url = resolved.get(gn_url)
            if wsj_url and wsj_url != gn_url:
                art["resolved_url"] = wsj_url
                print(f"    {gn_url[:50]}... → {wsj_url[:50]}...")
    
    to_fetch = [a for a in articles if not a.get("image")]
    if not to_fetch:
        save_image_cache(cache)
        has_img = sum(1 for a in articles if a.get("image"))
        print(f"  配图完成: {has_img}/{len(articles)} 篇有图")
        return
    
    print(f"  配图提取 {len(to_fetch)} 篇...")
    
    # 第一轮：缓存 + HTTP og:image
    pw_needed = []
    for art in to_fetch:
        # Prefer resolved wsj.com URL for og:image extraction
        url = art.get("resolved_url") or art.get("url") or art.get("link", "")
        if not url:
            continue
        if url in cache:
            art["image"] = cache[url]
            if art["image"]:
                count += 1
            continue
        # HTTP og:image（快，但 wsj.com 会 401）
        img = fetch_og_image(url)
        if img:
            art["image"] = img
            cache[url] = img
            count += 1
        else:
            pw_needed.append((art, url))
    
    # 第二轮：Playwright 批量提取 wsj.com 文章的 og:image
    if pw_needed:
        pw_urls = [url for _, url in pw_needed]
        print(f"  Playwright 批量提取 {len(pw_urls)} 篇 og:image...")
        results = pw_batch_og_images(pw_urls, timeout=12)
        for art, url in pw_needed:
            img = results.get(url, "")
            art["image"] = img
            cache[url] = img
            if img:
                count += 1

    save_image_cache(cache)
    has_img = sum(1 for a in articles if a.get("image"))
    print(f"  配图完成: {has_img}/{len(articles)} 篇有图")


# ── 跨日去重 ──────────────────────────────────────────
def load_seen_urls():
    """加载过去 DEDUP_DAYS 天内已发过的文章 URL"""
    if SEEN_URLS_FILE.exists():
        try:
            data = json.loads(SEEN_URLS_FILE.read_text())
            cutoff = (datetime.now() - timedelta(days=DEDUP_DAYS)).timestamp()
            # 只保留 DEDUP_DAYS 天内的记录
            fresh = {k: v for k, v in data.items() if v > cutoff}
            return fresh
        except:
            return {}
    return {}

def save_seen_urls(articles):
    """保存本次采集的文章 URL 到去重文件"""
    data = load_seen_urls()
    now = datetime.now().timestamp()
    for a in articles:
        url = a.get("url") or a.get("link", "")
        if url:
            data[url] = now
    # 清理过期记录
    cutoff = (datetime.now() - timedelta(days=DEDUP_DAYS)).timestamp()
    data = {k: v for k, v in data.items() if v > cutoff}
    SEEN_URLS_FILE.write_text(json.dumps(data, ensure_ascii=False))
    print(f"  去重库: {len(data)} 条记录")


# ── wsj.com 登录 cookie 提取 ─────────────────────────
def get_chrome_cookies_for_wsj():
    """从 Chrome cookie 库提取 wsj.com 的登录 cookie
    需要安装 browser-cookie3: pip3 install browser-cookie3
    首次使用需要 security unlock-keychain 授权"""
    try:
        # 先解锁 keychain，让 browser-cookie3 能解密 cookie
        import subprocess
        subprocess.run(
            ["security", "unlock-keychain", "-p", "", 
             os.path.expanduser("~/Library/Keychains/login.keychain-db")],
            capture_output=True, timeout=5
        )
        
        import browser_cookie3
        cj = browser_cookie3.chrome(domain_name="wsj.com")
        cookies = []
        for c in cj:
            cookies.append({
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path or "/",
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            })
        # 也提取 cn.wsj.com 的 cookie
        try:
            cj_cn = browser_cookie3.chrome(domain_name="cn.wsj.com")
            for c in cj_cn:
                cookies.append({
                    "name": c.name,
                    "value": c.value,
                    "domain": c.domain,
                    "path": c.path or "/",
                    "httpOnly": True,
                    "secure": True,
                    "sameSite": "Lax",
                })
        except:
            pass
        return cookies
    except Exception as e:
        print(f"  [cookie提取失败] {e}")
        return []


def pw_fetch_article_with_cookies(url, timeout=15):
    """用 Playwright + Chrome 登录 cookie 抓取文章页，返回 (text, html, og_image)
    适用于 wsj.com 和 cn.wsj.com 的付费墙文章"""
    import asyncio
    from playwright.async_api import async_playwright
    
    async def _fetch():
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, channel="chrome")
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                viewport={"width": 1920, "height": 1080},
                locale="zh-CN" if "cn.wsj.com" in url else "en-US",
            )
            # 注入 Chrome 登录 cookie
            cookies = get_chrome_cookies_for_wsj()
            if cookies:
                try:
                    await context.add_cookies(cookies)
                except Exception as e:
                    print(f"    [cookie注入失败] {e}")
            
            page = await context.new_page()
            try:
                resp = await page.goto(url, wait_until="networkidle", timeout=timeout*1000)
                if not resp or resp.status != 200:
                    await browser.close()
                    return None, None, ""
                await page.wait_for_timeout(1000)
                text = await page.inner_text("body")
                html = await page.content()
                
                # 提取 og:image
                og_image = ""
                m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
                if m:
                    og_image = m.group(1)
                    if "/social" in og_image:
                        og_image = og_image.replace("/social", "/large")
                
                return text, html, og_image
            except Exception as e:
                print(f"    [pw_cookie错误] {e}")
                return None, None, ""
            finally:
                await browser.close()
    
    return asyncio.run(_fetch())


# ── 主采集函数 ───────────────────────────────────────

_wsj_tab_ws_url = None

def _get_wsj_tab_ws_url():
    global _wsj_tab_ws_url
    if _wsj_tab_ws_url:
        return _wsj_tab_ws_url
    try:
        import urllib.request
        resp = urllib.request.urlopen("http://127.0.0.1:9222/json", timeout=5)
        tabs = json.loads(resp.read())
    except:
        return None
    for t in tabs:
        url = t.get("url", "")
        if t.get("type") == "page" and "wsj.com" in url and "cn.wsj.com" not in url:
            _wsj_tab_ws_url = t["webSocketDebuggerUrl"]
            return _wsj_tab_ws_url
    try:
        import urllib.request
        resp = urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:9222/json/new?https://www.wsj.com/", method="PUT"), timeout=10)
        tab = json.loads(resp.read())
        _wsj_tab_ws_url = tab.get("webSocketDebuggerUrl")
        time.sleep(3)
    except:
        pass
    return _wsj_tab_ws_url


async def _fetch_article_via_ws(ws, url, mid_start):
    """在已有的WebSocket连接上抓取单篇文章"""
    mid = mid_start
    
    # 导航
    await ws.send(json.dumps({"id": mid, "method": "Page.navigate", "params": {"url": url}}))
    json.loads(await _ws_recv_timeout(ws))
    mid += 1
    
    # 等待渲染（增加重试：body太小则继续等）
    for w in range(5):
        await asyncio.sleep(2)
        js = "document.body ? document.body.innerHTML.length : 0"
        await ws.send(json.dumps({"id": mid, "method": "Runtime.evaluate", "params": {"expression": js, "returnByValue": True}}))
        r = json.loads(await _ws_recv_timeout(ws))
        mid += 1
        sz = r.get("result", {}).get("result", {}).get("value", 0)
        if sz > 10000:
            break
    
    # 提取内容
    js_extract = """
    (() => {
        var title = '';
        var h1 = document.querySelector('h1');
        if (h1) title = h1.textContent.trim();
        if (!title) {
            var m = document.querySelector('meta[property="og:title"]');
            if (m) title = m.getAttribute('content') || '';
        }
        var paragraphs = [];
        var ps = document.querySelectorAll('article p');
        if (ps.length === 0) ps = document.querySelectorAll('section[data-module] p');
        if (ps.length === 0) ps = document.querySelectorAll('div[class*="article"] p');
        if (ps.length === 0) ps = document.querySelectorAll('main p');
        ps.forEach(function(p) {
            var t = p.textContent.trim();
            if (t.length > 20) paragraphs.push(t);
        });
        var fullText = paragraphs.join('\\n');
        var ogImg = '';
        var mi = document.querySelector('meta[property="og:image"]');
        if (mi) ogImg = mi.getAttribute('content') || '';
        var figImgs = [];
        document.querySelectorAll('figure img').forEach(function(img) {
            var src = img.src || img.getAttribute('data-src') || '';
            if (src && src.indexOf('wsj.net') !== -1) {
                if (src.indexOf('width=') === -1) {
                    src = src + (src.indexOf('?') !== -1 ? '&' : '?') + 'width=700';
                }
                figImgs.push(src);
            }
        });
        var figcaption = '';
        var fc = document.querySelector('figcaption');
        if (fc) figcaption = fc.textContent.trim();
        var dek = '';
        // 优先用og:description（最可靠的导语来源）
        var ogDesc = document.querySelector('meta[property="og:description"]');
        if (ogDesc) dek = (ogDesc.getAttribute('content') || '').trim();
        if (!dek) {
            var metaDesc = document.querySelector('meta[name="description"]');
            if (metaDesc) dek = (metaDesc.getAttribute('content') || '').trim();
        }
        if (!dek) {
            var dekEl = document.querySelector('h2[data-testid="dek-block"]');
            if (dekEl) dek = dekEl.textContent.trim();
        }
        if (!dek) {
            var dekP = document.querySelector('p.dek, p[class*="dek"]');
            if (dekP) dek = dekP.textContent.trim();
        }
        var pubTime = '';
        var timeEl = document.querySelector('time[datetime]');
        if (timeEl) pubTime = timeEl.getAttribute('datetime') || '';
        if (!pubTime) {
            var metaTime = document.querySelector('meta[property="article:published_time"]');
            if (metaTime) pubTime = metaTime.getAttribute('content') || '';
        }
        if (!pubTime) {
            var dateEl = document.querySelector('.article-timestamp, .timestamp, [data-timestamp]');
            if (dateEl) pubTime = dateEl.textContent || dateEl.getAttribute('data-timestamp') || '';
        }
        var is404 = title === '404' || title.indexOf('Not Found') !== -1;
        return JSON.stringify({
            title: title.substring(0, 200),
            fullText: fullText.substring(0, 10000),
            paraCount: paragraphs.length,
            ogImage: ogImg,
            figImgs: figImgs,
            figcaption: figcaption.substring(0, 200),
            is404: is404,
            pubTime: pubTime,
            dek: dek
        });
    })()
    """
    await ws.send(json.dumps({"id": mid, "method": "Runtime.evaluate", "params": {"expression": js_extract, "returnByValue": True}}))
    r = json.loads(await _ws_recv_timeout(ws))
    mid += 1
    
    return json.loads(r.get("result", {}).get("result", {}).get("value", "{}")), mid


def _get_cn_tab_ws_url():
    """获取cn.wsj.com tab的WebSocket URL"""
    try:
        tabs = json.loads(urllib.request.urlopen("http://127.0.0.1:9222/json").read())
        for t in tabs:
            if t.get("type") == "page" and "cn.wsj.com" in (t.get("url") or ""):
                return t.get("webSocketDebuggerUrl")
    except:
        pass
    return None


async def _retry_fetch_deks(articles):
    """对没有导语的文章重试CDP抓取dek"""
    cn_urls = [a for a in articles if "cn.wsj.com" in (a.get("url") or "")]
    wsj_urls = [a for a in articles if "cn.wsj.com" not in (a.get("url") or "")]
    
    for group, get_tab_fn, label in [
        (cn_urls, _get_cn_tab_ws_url, "cn"),
        (wsj_urls, _get_wsj_tab_ws_url, "wsj"),
    ]:
        if not group:
            continue
        ws_url = get_tab_fn()
        if not ws_url:
            print(f"  [{label}] 无法获取tab，跳过重试")
            continue
        async with websockets.connect(ws_url, max_size=10*1024*1024) as ws:
            mid = 300
            for a in group:
                url = a.get("url", "")
                try:
                    r, mid = await _fetch_article_via_ws(ws, url, mid)
                    if r and r.get("dek") and len(r["dek"]) > 10:
                        a["lead"] = r["dek"]
                        a["lead_from"] = "cdp_retry"
                        print(f"  [{label}] 补抓导语成功: {a.get('title','')[:30]}")
                except Exception as e:
                    print(f"  [{label}] 重试失败: {str(e)[:40]}")


async def _fetch_all(articles):
    """用WebSocket连接抓取所有文章（cn.wsj.com和wsj.com分别用各自的tab）"""
    results = []
    success = 0
    has_text = 0
    has_img = 0
    has_fc = 0
    has_pub = 0

    # 分组：cn.wsj.com文章 和 wsj.com文章
    cn_arts = [a for a in articles if "cn.wsj.com" in (a.get("url") or "")]
    wsj_arts = [a for a in articles if "cn.wsj.com" not in (a.get("url") or "") and "wsj.com" in (a.get("url") or "")]
    other_arts = [a for a in articles if "wsj.com" not in (a.get("url") or "")]
    results.extend(other_arts)

    # 1. 抓取 cn.wsj.com 文章（用 cn.wsj.com tab）
    if cn_arts:
        cn_ws_url = _get_cn_tab_ws_url()
        if cn_ws_url:
            print(f"  [CDP] cn.wsj.com: {len(cn_arts)}篇")
            mid = 100
            async with websockets.connect(cn_ws_url, max_size=10*1024*1024) as ws:
                for i, a in enumerate(cn_arts):
                    url = a.get("url", "")
                    try:
                        r, mid = await _fetch_article_via_ws(ws, url, mid)
                        if r and not r.get("is404"):
                            if r.get("fullText") and len(r["fullText"]) > 100:
                                a["fulltext"] = r["fullText"]
                                has_text += 1
                            if r.get("figImgs"):
                                a["image"] = r["figImgs"][0]
                                a["image_large"] = r["figImgs"][0]
                                has_img += 1
                            elif r.get("ogImage"):
                                a["image"] = r["ogImage"]
                                has_img += 1
                            if r.get("figcaption"):
                                a["image_caption"] = r["figcaption"]
                                has_fc += 1
                            if r.get("pubTime"):
                                a["published"] = r["pubTime"]
                                has_pub += 1
                            if r.get("dek") and len(r.get("dek", "")) > 10:
                                a["lead"] = r["dek"]
                                a["lead_from"] = "cdp_dek"
                            # 更新标题：详情页h1 > og:title > 原标题
                            if r.get("title") and len(r["title"]) >= 4:
                                old_title = a.get("title", "")
                                new_title = r["title"]
                                if new_title != old_title and len(new_title) <= 200:
                                    a["title"] = new_title
                                    a["title_fixed"] = True
                            # fallback：CDP没拿到dek时用首页summary
                            if not a.get("lead") and a.get("summary"):
                                a["lead"] = a["summary"]
                                a["lead_from"] = "homepage_summary"
                            success += 1
                    except Exception as e:
                        print(f"    cn [{i+1}] 错误: {e}")
                    results.append(a)
                    if (i + 1) % 10 == 0:
                        print(f"    cn [{i+1}/{len(cn_arts)}] 成功{success} 正文{has_text} 时间{has_pub}")
        else:
            print("  [CDP] 无法获取cn.wsj.com tab，跳过")
            results.extend(cn_arts)

    # 2. 抓取 wsj.com 文章（用 wsj.com tab）
    if wsj_arts:
        wsj_ws_url = _get_wsj_tab_ws_url()
        if wsj_ws_url:
            print(f"  [CDP] wsj.com: {len(wsj_arts)}篇")
            mid = 200
            async with websockets.connect(wsj_ws_url, max_size=10*1024*1024) as ws:
                for i, a in enumerate(wsj_arts):
                    url = a.get("url", "")
                    try:
                        r, mid = await _fetch_article_via_ws(ws, url, mid)
                        if r and not r.get("is404"):
                            if r.get("fullText") and len(r["fullText"]) > 100:
                                a["fulltext"] = r["fullText"]
                                has_text += 1
                            if r.get("figImgs"):
                                a["image"] = r["figImgs"][0]
                                a["image_large"] = r["figImgs"][0]
                                has_img += 1
                            elif r.get("ogImage"):
                                a["image"] = r["ogImage"]
                                has_img += 1
                            if r.get("figcaption"):
                                a["image_caption"] = r["figcaption"]
                                has_fc += 1
                            if r.get("pubTime"):
                                a["published"] = r["pubTime"]
                                has_pub += 1
                            if r.get("dek") and len(r.get("dek", "")) > 10:
                                a["lead"] = r["dek"]
                                a["lead_from"] = "cdp_dek"
                            # 更新标题：详情页h1 > og:title > 原标题
                            if r.get("title") and len(r["title"]) >= 4:
                                old_title = a.get("title", "")
                                new_title = r["title"]
                                if new_title != old_title and len(new_title) <= 200:
                                    a["title"] = new_title
                                    a["title_fixed"] = True
                            success += 1
                    except Exception as e:
                        print(f"    wsj [{i+1}] 错误: {e}")
                    results.append(a)
                    if (i + 1) % 10 == 0:
                        print(f"    wsj [{i+1}/{len(wsj_arts)}] 成功{success} 正文{has_text} 图片{has_img} figcaption{has_fc}")
        else:
            print("  [CDP] 无法获取wsj.com tab，跳过")
            results.extend(wsj_arts)

    print(f"  完成: {success}/{len(articles)} 成功, {has_text}篇正文, {has_img}篇有图, {has_fc}篇figcaption, {has_pub}篇有发布时间")
    return results


def cdp_fetch_batch(articles, max_concurrent=1):
    global _wsj_tab_ws_url
    _wsj_tab_ws_url = None  # 清除缓存，每次重新获取
    print(f"  CDP批量抓取 {len(articles)} 篇文章正文+图片...")
    try:
        return asyncio.run(_fetch_all(articles))
    except Exception as e:
        print(f"  [CDP错误] {e}")
        return articles



def ensure_cdp_chrome(port=9222, profile="/tmp/chrome_debug_profile", timeout=40):
    """确保带 --remote-debugging-port 的调试 Chrome 在线（中文版采集的唯一入口）。

    cn.wsj.com 只能通过 CDP 采集。Mac 重启或手工关闭后调试 Chrome 消失，
    采集会静默退化为纯 RSS —— 中文版整批丢失（2026-10-09 事故）。
    此函数在采集前自愈：端口无响应时，从主 Chrome profile 复制登录 Cookies
    并重新拉起调试实例（不同 user-data-dir，不与用户日常 Chrome 冲突）。
    """
    import subprocess, shutil, os, time as _time, urllib.request as _url
    probe = "http://127.0.0.1:%d/json/version" % port
    try:
        _url.urlopen(probe, timeout=3).read()
        return True
    except Exception:
        pass
    print("  \u26a0\ufe0f CDP %d 无响应 —— 重建调试 Chrome（中文版采集依赖）" % port)
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if not os.path.exists(chrome):
        print("  \u2717 未找到 Google Chrome，跳过")
        return False
    src = os.path.expanduser("~/Library/Application Support/Google/Chrome")
    dst_default = os.path.join(profile, "Default")
    try:
        os.makedirs(dst_default, exist_ok=True)
        for fn in ("Cookies", "Cookies-wal", "Cookies-shm"):
            sp = os.path.join(src, "Default", fn)
            if os.path.exists(sp):
                shutil.copy2(sp, os.path.join(dst_default, fn))
        lsp = os.path.join(src, "Local State")
        if os.path.exists(lsp):
            shutil.copy2(lsp, os.path.join(profile, "Local State"))
    except Exception as e:
        print("  \u26a0\ufe0f 复制 Cookies 失败: %s" % e)
    try:
        logf = open("/tmp/chrome_debug.log", "a")
        subprocess.Popen(
            [chrome, "--user-data-dir=" + profile,
             "--remote-debugging-port=%d" % port,
             "--no-first-run", "--no-default-browser-check"],
            stdout=logf, stderr=subprocess.STDOUT, start_new_session=True,
        )
    except Exception as e:
        print("  \u2717 启动调试 Chrome 失败: %s" % e)
        return False
    for _ in range(int(timeout)):
        _time.sleep(1)
        try:
            _url.urlopen(probe, timeout=2).read()
            print("  \u2713 调试 Chrome 已就绪 (port %d)" % port)
            return True
        except Exception:
            continue
    print("  \u2717 调试 Chrome 启动超时")
    return False


def collect_all():
    print(f"[{datetime.now(SH_TZ).strftime('%H:%M:%S')}] WSJ 采集启动")
    t0 = time.time()

    # 自愈：确保中文版采集所需的 CDP 调试 Chrome 在线（重启后必需）
    ensure_cdp_chrome()

    # 加载去重库
    seen_urls = load_seen_urls()
    dedup_count = len(seen_urls)
    print(f"  去重库: {dedup_count} 条历史记录")

    # 1. cn.wsj.com 首页 (stealth Playwright)
    print("  === cn.wsj.com ===")
    cn_articles = scrape_cn_homepage(limit=CN_ARTICLES_LIMIT)
    for a in cn_articles:
        a['section'] = '🇨🇳 中文版'
        a['source'] = 'cn_home'
        if a.get('pub_time') and not a.get('published'):
            a['published'] = a['pub_time']
        # v37k: CDP 提取的 og:description 作为导语
        if a.get('summary') and len(a.get('summary','')) > 10:
            a['lead'] = a['summary']
            a['lead_from'] = 'og_description'
    
    # 去重：过滤掉已发过的文章
    before = len(cn_articles)
    cn_articles = [a for a in cn_articles if a.get("url") not in seen_urls]
    removed = before - len(cn_articles)
    if removed:
        print(f"  去重: 移除 {removed} 篇已发文章")

    # 2. cn.wsj.com 全文（有 cookie 的用 Playwright，否则跳过）
    if cn_articles:
        # 尝试用 cookie 方式获取全文
        cn_articles = cdp_fetch_batch(cn_articles)

    # 3. RSS (Google News WSJ feeds)
    print("  === RSS (Google News WSJ) ===")
    rss_articles = collect_rss()
    
    # RSS 去重
    before = len(rss_articles)
    rss_articles = [a for a in rss_articles if (a.get("link") or a.get("url")) not in seen_urls]
    removed = before - len(rss_articles)
    if removed:
        print(f"  去重: 移除 {removed} 篇已发RSS文章")

    # v40: RSS 文章与 cn_home 同样以 RSS description/summary 作为英文导语底稿
    # （此前 RSS 分支缺少该赋值，lead 恒为空，发布时被回填 gate fact 句 → 导语=核心事实）
    for a in rss_articles:
        if not a.get("lead") and a.get("summary") and len(a["summary"]) > 10:
            a["lead"] = a["summary"]
            a["lead_from"] = "rss_description"
    n_lead = sum(1 for a in rss_articles if a.get("lead"))
    print(f"  RSS 导语底稿: {n_lead}/{len(rss_articles)} 篇")

    # 4. RSS 文章也抓正文（Playwright + cookies）
    if rss_articles:
        rss_articles = cdp_fetch_batch(rss_articles)
    
    # 5. 所有文章配图
    all_articles = cn_articles + rss_articles

    # ── URL + 标题去重：同一URL或相似标题只保留第一篇 ──
    seen_urls_batch = set()
    seen_titles = []
    deduped = []
    title_dup = 0
    url_dup = 0
    for a in all_articles:
        url = a.get('url') or a.get('link', '')
        title = a.get('title', '').strip()
        if url and url in seen_urls_batch:
            url_dup += 1
            continue
        if title and len(title) >= 8:
            is_dup = False
            for st in seen_titles:
                if title == st:
                    is_dup = True
                    break
                if len(title) >= 10 and len(st) >= 10:
                    shorter = title if len(title) <= len(st) else st
                    longer = st if len(title) <= len(st) else title
                    if shorter in longer:
                        is_dup = True
                        break
            if is_dup:
                title_dup += 1
                continue
        if url:
            seen_urls_batch.add(url)
        if title:
            seen_titles.append(title)
        deduped.append(a)
    removed = len(all_articles) - len(deduped)
    if removed > 0:
        print(f"  去重: {len(all_articles)} -> {len(deduped)} (URL重复{url_dup} + 标题重复{title_dup})")
    all_articles = deduped

    # ── 剔除连接占位页等坏条目（2026-12-07）──
    # 采集期偶发抓到 "Connecting to..." 连接占位页：它没有发布时间，
    # 会让下游 publication_dates_unverified 门禁拒掉整期发布
    # （2026-11-28 / 2026-11-29 两期事故）。在进渲染与去重库之前剔除，
    # 下游门禁本身保持 fail-closed 不变。
    _placeholder_re = re.compile(r'^\s*connecting\b', re.I)
    _kept = []
    _dropped_placeholder = 0
    _dropped_incomplete = 0
    for _a in all_articles:
        _t = (_a.get('title') or '').strip()
        _u = (_a.get('url') or _a.get('link') or '').strip()
        if _placeholder_re.match(_t):
            _dropped_placeholder += 1
            continue
        if not _t or not _u:
            _dropped_incomplete += 1
            continue
        _kept.append(_a)
    if _dropped_placeholder or _dropped_incomplete:
        print(f"  剔除坏条目: 占位页 {_dropped_placeholder} 条 / 无标题或无URL {_dropped_incomplete} 条")
    all_articles = _kept

    # ── 归一化 published 为带时区 ISO 8601 ──
    # 下游日期过滤接受无时区字符串，但发布质量闸(cron_wsj_verify_html.publication_time)
    # 要求显式时区；RSS 偶发 `2026-10-09 08:23` 这类无时区值会导致
    # publication_dates_unverified → 整轮拒绝发布（2026-10-09 事故）。
    # 采集阶段统一归一化，两端一致。
    from email.utils import parsedate_to_datetime as _rd2dt
    _pub_re = re.compile(r'(\d{4})[-/\u5e74](\d{1,2})[-/\u6708](\d{1,2})\u65e5?[ T]*(\d{1,2}):(\d{2})(?::(\d{2}))?')

    def _normalize_published(pub):
        if not pub or not isinstance(pub, str):
            return pub
        text = pub.strip()
        dt = None
        try:
            dt = _rd2dt(text)
        except Exception:
            dt = None
        if dt is None:
            try:
                dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
            except Exception:
                dt = None
        if dt is None:
            m = _pub_re.match(text)
            if m:
                dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                              int(m.group(4)), int(m.group(5)), int(m.group(6) or 0))
                _zm = re.search(r'\b(ET|EST|EDT|CST|PST|PDT|GMT|UTC)\b', text)
                if _zm:
                    _off = {'ET': -5, 'EST': -5, 'EDT': -4, 'CST': 8, 'PST': -8,
                            'PDT': -7, 'GMT': 0, 'UTC': 0}.get(_zm.group(1), 0)
                    dt = dt.replace(tzinfo=timezone(timedelta(hours=_off)))
        if dt is None:
            return pub
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    _norm_n = 0
    for a in all_articles:
        old = a.get('published')
        if old:
            new = _normalize_published(old)
            if new != old:
                a['published'] = new
                _norm_n += 1
    if _norm_n:
        print(f"  日期归一化: {_norm_n} 篇")

    # ── 日期过滤：只保留 MAX_ARTICLE_AGE_DAYS 天内的文章 ──
    from email.utils import parsedate_to_datetime
    now = datetime.now(SH_TZ)
    cutoff = now - timedelta(days=MAX_ARTICLE_AGE_DAYS)

    def _parse_published_date(a):
        """解析文章发布日期，返回 datetime。解析失败返回 None。"""
        pub = a.get('published', '')
        if not pub:
            return None  # cn.wsj.com 首页文章无 published 字段
        try:
            return parsedate_to_datetime(pub).astimezone(SH_TZ)
        except Exception:
            pass
        try:
            dt = datetime.fromisoformat(pub.replace('Z', '+00:00'))
            return dt.astimezone(SH_TZ)
        except Exception:
            pass
        try:
            # cn.wsj.com 格式: "2026年7月24日 10:10 CST"
            m = re.match(r'(\d{4})年(\d{1,2})月(\d{1,2})日\s+(\d{1,2}):(\d{2})\s+(CST|GMT|EST|PST|UTC)', pub)
            if m:
                tz_map = {'CST': timezone(timedelta(hours=8)), 'GMT': timezone.utc,
                          'EST': timezone(timedelta(hours=-5)), 'PST': timezone(timedelta(hours=-8)), 'UTC': timezone.utc}
                tz = tz_map.get(m.group(6), SH_TZ)
                dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                              int(m.group(4)), int(m.group(5)), tzinfo=tz)
                return dt.astimezone(SH_TZ)
        except Exception:
            pass
        try:
            # wsj.com 格式: "Aug. 21, 2026 10:00 am ET"
            m = re.match(r'(\w+)\.?\s+(\d{1,2}),?\s+(\d{4})\s+(\d{1,2}):(\d{2})\s*(am|pm)\s+(ET|CST|EST|PST|PDT|GMT|UTC)', pub)
            if m:
                months = {'Jan':1,'Feb':2,'Mar':3,'Apr':4,'May':5,'Jun':6,'Jul':7,'Aug':8,'Sep':9,'Oct':10,'Nov':11,'Dec':12}
                mon = months.get(m.group(1)[:3], 1)
                hour = int(m.group(4))
                if m.group(6) == 'pm' and hour < 12:
                    hour += 12
                tz_map = {'ET': timezone(timedelta(hours=-5)), 'CST': timezone(timedelta(hours=8)),
                          'EST': timezone(timedelta(hours=-5)), 'PST': timezone(timedelta(hours=-8)),
                          'PDT': timezone(timedelta(hours=-7)), 'GMT': timezone.utc, 'UTC': timezone.utc}
                tz = tz_map.get(m.group(7), SH_TZ)
                dt = datetime(int(m.group(3)), mon, int(m.group(2)), hour, int(m.group(5)), tzinfo=tz)
                return dt.astimezone(SH_TZ)
        except Exception:
            pass
        return None

    before_filter = len(all_articles)
    # 只过滤有日期且超过 MAX_ARTICLE_AGE_DAYS 的文章
    # 无日期的 cn.wsj.com 文章保留（首页推荐默认最新），但排序时给中性分
    # 有日期的：过滤超过 MAX_ARTICLE_AGE_DAYS 天的
    # 无日期的：保留（cn.wsj.com首页文章默认是最新推荐）
    has_date = sum(1 for a in all_articles if _parse_published_date(a))
    no_date = len(all_articles) - has_date
    all_articles = [a for a in all_articles if not (dt := _parse_published_date(a)) or dt >= cutoff]
    removed_age = before_filter - len(all_articles)
    print(f"  日期过滤: {has_date}篇有日期({no_date}篇无日期保留), 移除 {removed_age} 篇超过 {MAX_ARTICLE_AGE_DAYS} 天的文章")

    # ── 统一排序权重 ──
    # 时间分 (0-100) + 主题分 (0-30) + cn首页加权 (+10)
    # 无日期的 cn.wsj.com 文章给中性时间分 50（相当于 24-48h），不保底 100
    def _article_score(a):
        # 时间分
        pub_dt = _parse_published_date(a)
        if pub_dt is None:
            time_score = 50  # 无日期 → 中性分，不加分也不扣分
        else:
            age_hours = (now - pub_dt).total_seconds() / 3600
            if age_hours <= 12:
                time_score = 100
            elif age_hours <= 24:
                time_score = 80
            elif age_hours <= 48:
                time_score = 50
            else:
                time_score = 20

        # 主题分
        title = a.get('title', '') + ' ' + (a.get('ai_summary', '') or '')
        topic_score = 5  # 默认
        tech_kw = ['AI', '芯片', '科技', '技术', '人工智能', '数据', '算法', '机器人', '量子',
                     '华为', '英伟达', 'OpenAI', 'DeepSeek', '谷歌', '苹果', '微软', '特斯拉',
                     '互联网', '半导体', '算力', '大模型', '开源', '网络安全', '黑客']
        pol_kw = ['特朗普', '习近平', '政治', '政策', '制裁', '关税', '中美', '美中',
                   '台湾', '地缘', '战争', '军事', '外交', '白宫', '国会', '拜登',
                   '俄乌', '伊朗', '中东', '南海', '核', '导弹', '北约', 'NATO']
        fin_kw = ['市场', '并购', 'IPO', '股票', '债券', '比特币', '投资', '基金',
                   '央行', '利率', 'GDP', '通胀']
        for kw in tech_kw:
            if kw in title:
                topic_score = 30
                break
        if topic_score < 30:
            for kw in pol_kw:
                if kw in title:
                    topic_score = 25
                    break
        if topic_score < 25:
            for kw in fin_kw:
                if kw in title:
                    topic_score = 15
                    break

        # cn 首页加权
        cn_bonus = 200 if a.get('source') == 'cn_home' else 0

        return -(time_score + topic_score + cn_bonus)  # 负数用于降序

    all_articles.sort(key=_article_score)

    # 6. 去重记录不在采集阶段保存！
    # save_seen_urls 只在 generate_and_publish.py 成功发布后调用
    # 否则同一天重跑会导致所有文章被过滤

    elapsed = time.time() - t0
    has_img = sum(1 for a in all_articles if a.get('image'))
    print(f"\n  采集总计: CN {len(cn_articles)} + RSS {len(rss_articles)} = {len(all_articles)} 篇")
    print(f"  配图: {has_img}/{len(all_articles)} 篇有图")
    print(f"  采集耗时: {elapsed:.1f}s")

    result = {
        "date": datetime.now(SH_TZ).strftime("%Y年%m月%d日"),
        "article_count": len(all_articles),
        "articles": all_articles,
    }
    print("\n===COLLECT_RESULT_START===")
    print(json.dumps(result, ensure_ascii=False))
    print("===COLLECT_RESULT_END===")


# 别名
scrape_cn_homepage = scrape_cn_homepage_cdp

if __name__ == "__main__":
    collect_all()

#!/usr/bin/env python3
"""CDP WebSocket版wsj.com正文+图片抓取
替代Playwright的fetch_fulltext_batch + pw_fetch_og_image
"""

SH_TZ = timezone(timedelta(hours=8))

# CDP tab缓存
#!/usr/bin/env python3
"""修复cdp_fetch_batch：用一个async session处理所有文章"""

SH_TZ = timezone(timedelta(hours=8))