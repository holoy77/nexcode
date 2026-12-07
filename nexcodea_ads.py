import json
import os
import re
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

from selenium.webdriver.common.by import By
from seleniumbase import SB

LOGIN_URL = "https://clientes.nexcodea.com/login"
ADS_URL = "https://clientes.nexcodea.com/tiempo-gratis"
PROXY_HOST = "127.0.0.1"
PROXY_PORT = 10808
TARGET_MINUTES = 23 * 60 + 50
MAX_ROUNDS = 120
COOKIE_FILE = Path("cookies.json")
SHOT_DIR = Path("screenshots")
SHOT_DIR.mkdir(exist_ok=True)


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def send_tg(text: str) -> None:
    token = os.getenv("TG_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TG_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
    except Exception as e:
        log(f"Telegram 通知发送失败: {e}")


def send_tg_photo(photo_path: Path, caption: str = "") -> None:
    token = os.getenv("TG_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TG_CHAT_ID", "").strip()
    if not token or not chat_id or not photo_path.exists():
        return
    try:
        boundary = f"----WebKitFormBoundary{int(time.time() * 1000)}"
        parts = []

        def add_field(name: str, val: str):
            parts.append(f"--{boundary}\r\n".encode())
            parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
            parts.append(f"{val}\r\n".encode())

        add_field("chat_id", chat_id)
        if caption:
            add_field("caption", caption[:900])

        parts.append(f"--{boundary}\r\n".encode())
        parts.append(
            f'Content-Disposition: form-data; name="photo"; filename="{photo_path.name}"\r\n'.encode()
        )
        parts.append(b"Content-Type: image/png\r\n\r\n")
        parts.append(photo_path.read_bytes())
        parts.append(f"\r\n--{boundary}--\r\n".encode())

        body = b"".join(parts)
        url = f"https://api.telegram.org/bot{token}/sendPhoto"
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
    except Exception as e:
        log(f"Telegram 发送截图失败: {e}")


def parse_hy2_to_singbox(hy2_url: str) -> dict:
    parsed = urllib.parse.urlparse(hy2_url.strip())
    if parsed.scheme not in ("hysteria2", "hy2"):
        raise ValueError(f"不支持的协议: {parsed.scheme}，请提供 hysteria2:// 或 hy2:// 链接")

    password = urllib.parse.unquote(parsed.username or "")
    if parsed.password:
        password = f"{password}:{urllib.parse.unquote(parsed.password)}"

    server = parsed.hostname
    port = parsed.port or 443
    qs = urllib.parse.parse_qs(parsed.query)

    def get_param(key: str, default: str = "") -> str:
        return qs.get(key, [default])[0]

    sni = get_param("sni", server)
    insecure = get_param("insecure", "0").lower() in ("1", "true", "yes")
    obfs_type = get_param("obfs", "")
    obfs_password = get_param("obfs-password", "")
    alpn_raw = get_param("alpn", "")

    outbound = {
        "type": "hysteria2",
        "tag": "proxy",
        "server": server,
        "server_port": int(port),
        "password": password,
        "tls": {
            "enabled": True,
            "server_name": sni,
            "insecure": insecure,
        },
    }

    if alpn_raw:
        outbound["tls"]["alpn"] = [x.strip() for x in alpn_raw.split(",") if x.strip()]

    if obfs_type:
        outbound["obfs"] = {
            "type": obfs_type,
            "password": obfs_password,
        }

    return {
        "log": {"level": "warn"},
        "inbounds": [
            {
                "type": "mixed",
                "tag": "mixed-in",
                "listen": PROXY_HOST,
                "listen_port": PROXY_PORT,
            }
        ],
        "outbounds": [outbound, {"type": "direct", "tag": "direct"}],
    }


def test_proxy_connectivity() -> None:
    proxy_url = f"http://{PROXY_HOST}:{PROXY_PORT}"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )
    try:
        with opener.open("https://api.ipify.org", timeout=15) as resp:
            ip = resp.read().decode("utf-8", errors="ignore").strip()
            log(f"HY2 代理连通性正常，当前出口 IP: {ip}")
    except Exception as e:
        log(f"警告：HY2 代理连通性检测失败（{e}），请确认节点是否可用")


def start_singbox(hy2_url: str):
    if not hy2_url:
        log("未配置 HY2_URL，将直连运行")
        return None

    cfg = parse_hy2_to_singbox(hy2_url)
    cfg_path = Path("singbox_config.json")
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    proc = subprocess.Popen(
        ["sing-box", "run", "-c", str(cfg_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    for _ in range(30):
        try:
            with socket.create_connection((PROXY_HOST, PROXY_PORT), timeout=1):
                log(f"sing-box 已启动并监听 {PROXY_HOST}:{PROXY_PORT}")
                test_proxy_connectivity()
                return proc
        except OSError:
            time.sleep(0.5)

    out = ""
    if proc.poll() is not None and proc.stdout:
        out = proc.stdout.read()
    raise RuntimeError(f"sing-box 启动超时或失败:\n{out}")


def parse_cookies(raw: str) -> list:
    raw = raw.strip()
    if not raw:
        return []
    if raw.startswith("[") or raw.startswith("{"):
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        cookies = []
        for c in data:
            if "name" in c and "value" in c:
                cookies.append(
                    {
                        "name": c["name"],
                        "value": c["value"],
                        "domain": c.get("domain", "clientes.nexcodea.com"),
                        "path": c.get("path", "/"),
                    }
                )
        return cookies

    cookies = []
    for part in raw.split(";"):
        part = part.strip()
        if "=" in part:
            name, value = part.split("=", 1)
            cookies.append(
                {
                    "name": name.strip(),
                    "value": value.strip(),
                    "domain": "clientes.nexcodea.com",
                    "path": "/",
                }
            )
    return cookies


def load_cookies_from_file() -> list:
    if not COOKIE_FILE.exists():
        return []
    try:
        content = COOKIE_FILE.read_text(encoding="utf-8").strip()
        return parse_cookies(content)
    except Exception as e:
        log(f"读取本地 {COOKIE_FILE} 失败: {e}")
        return []


def save_cookies(sb) -> None:
    try:
        raw_cookies = sb.driver.get_cookies()
        cleaned = []
        for c in raw_cookies:
            if "name" in c and "value" in c:
                item = {
                    "name": c["name"],
                    "value": c["value"],
                    "domain": c.get("domain", "clientes.nexcodea.com"),
                    "path": c.get("path", "/"),
                }
                if "expiry" in c:
                    item["expiry"] = c["expiry"]
                cleaned.append(item)
        if cleaned:
            COOKIE_FILE.write_text(
                json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            has_remember = any(c["name"].startswith("remember_web") for c in cleaned)
            log(f"已自动保存 {len(cleaned)} 条 Cookie 到 {COOKIE_FILE}（含长期登录态: {has_remember}）")
    except Exception as e:
        log(f"保存 Cookie 失败: {e}")


def save_shot(sb, name: str, push_tg: bool = False) -> Path:
    path = SHOT_DIR / f"{name}.png"
    try:
        sb.save_screenshot(str(path))
        log(f"已保存调试截图: {path}")
        if push_tg:
            send_tg_photo(path, caption=f"NexCodea 调试截图: {name}")
    except Exception as e:
        log(f"保存截图 {name} 失败: {e}")
    return path


def is_logged_in(sb) -> bool:
    url = sb.get_current_url().lower()
    if "/login" in url:
        return False
    body = sb.get_text("body")
    return "Tiempo gratis" in body or "Ver anuncio" in body or "NexCodea Cloud" in body


def is_locked(sb) -> bool:
    body = sb.get_text("body")
    return "Banco lleno" in body or "se desbloquea cuando queden" in body


def try_cookie_login(sb, cookies: list, source_name: str) -> bool:
    if not cookies:
        return False
    log(f"尝试使用 {source_name} 登录（共 {len(cookies)} 条）...")
    try:
        sb.uc_open_with_reconnect(LOGIN_URL, reconnect_time=4)
        sb.sleep(2)
        sb.delete_all_cookies()
        for c in cookies:
            try:
                sb.add_cookie(c)
            except Exception:
                try:
                    sb.add_cookie({"name": c["name"], "value": c["value"], "path": "/"})
                except Exception:
                    pass
        sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
        sb.sleep(3)
        if is_logged_in(sb):
            log(f"{source_name} 登录成功")
            save_cookies(sb)
            return True
        log(f"{source_name} 已失效")
        return False
    except Exception as e:
        log(f"{source_name} 登录异常: {e}")
        return False


def solve_recaptcha(sb) -> bool:
    log("正在点击 reCAPTCHA 验证框...")
    try:
        iframe_sel = 'iframe[src*="recaptcha/api2/anchor"], iframe[title*="reCAPTCHA"]'
        sb.wait_for_element(iframe_sel, timeout=15)
        sb.switch_to_frame(iframe_sel)
        sb.wait_for_element("#recaptcha-anchor", timeout=10)
        sb.click("#recaptcha-anchor")
        for _ in range(20):
            checked = sb.get_attribute("#recaptcha-anchor", "aria-checked")
            if checked == "true":
                log("reCAPTCHA 验证通过")
                sb.switch_to_default_content()
                return True
            sb.sleep(0.5)
        sb.switch_to_default_content()
    except Exception as e:
        log(f"常规点击 reCAPTCHA 异常: {e}")
        try:
            sb.switch_to_default_content()
        except Exception:
            pass

    try:
        sb.uc_gui_click_captcha()
        sb.sleep(3)
        return True
    except Exception as e:
        log(f"GUI 点击 reCAPTCHA 失败: {e}")
        return False


def password_login(sb, email: str, password: str) -> bool:
    if not email or not password:
        raise RuntimeError("未配置 NEXCODEA_EMAIL 或 NEXCODEA_PASSWORD")

    log("使用邮箱密码登录...")
    sb.uc_open_with_reconnect(LOGIN_URL, reconnect_time=4)
    sb.sleep(2)
    sb.delete_all_cookies()
    sb.uc_open_with_reconnect(LOGIN_URL, reconnect_time=4)
    sb.sleep(2)

    sb.wait_for_element('input[type="email"], input[name="email"]', timeout=20)
    sb.type('input[type="email"], input[name="email"]', email)
    sb.type('input[type="password"], input[name="password"]', password)

    try:
        remember_sel = 'input[type="checkbox"]'
        if sb.is_element_present(remember_sel) and not sb.is_selected(remember_sel):
            sb.click(remember_sel)
    except Exception:
        pass

    solve_recaptcha(sb)
    sb.sleep(1)

    login_btn = '//button[contains(., "Iniciar sesión")] | //button[@type="submit"]'
    sb.click(login_btn)
    sb.sleep(5)

    if "/login" in sb.get_current_url().lower():
        save_shot(sb, "login_failed", push_tg=True)
        return False

    sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
    sb.sleep(3)
    ok = is_logged_in(sb)
    if ok:
        log("邮箱密码登录成功")
        save_cookies(sb)
    else:
        save_shot(sb, "login_failed_after_redirect", push_tg=True)
    return ok


def get_remaining_minutes(sb) -> int:
    text = sb.get_text("body")
    patterns = [
        r"(?m)^\s*(\d+)\s*h(?:oras?)?\s*(\d+)\s*m(?:in)?\s*$",
        r"(?m)^\s*(\d+)\s*h(?:oras?)?\s*$",
        r"(?m)^\s*(\d+)\s*min\s*$",
        r"(\d+)\s*h\s*(\d+)\s*min",
        r"(\d+)\s*min\s+restantes",
    ]
    for idx, pat in enumerate(patterns):
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            if idx in (0, 3):
                return int(m.group(1)) * 60 + int(m.group(2))
            if idx == 1:
                return int(m.group(1)) * 60
            return int(m.group(1))
    return -1


def close_extra_tabs(sb, main_handle: str) -> int:
    closed = 0
    for h in list(sb.driver.window_handles):
        if h != main_handle:
            try:
                sb.driver.switch_to.window(h)
                sb.driver.close()
                closed += 1
            except Exception:
                pass
    try:
        sb.driver.switch_to.window(main_handle)
    except Exception:
        if sb.driver.window_handles:
            sb.driver.switch_to.window(sb.driver.window_handles[0])
    return closed


def dump_modal_debug(sb, tag: str) -> None:
    try:
        info = sb.driver.execute_script(
            """
            const btnTexts = Array.from(document.querySelectorAll('button, a'))
              .filter(el => el.offsetParent !== null)
              .map(el => ({
                tag: el.tagName,
                text: (el.innerText || '').trim().replace(/\\s+/g, ' '),
                disabled: !!el.disabled,
                href: el.getAttribute('href') || ''
              }))
              .filter(x => /anuncio|continuar|cancelar|banco/i.test(x.text));
            return {
              url: location.href,
              buttons: btnTexts,
              bodySnippet: (document.body.innerText || '').slice(0, 800)
            };
            """
        )
        log(f"[DEBUG {tag}] URL={info.get('url')} | 按钮={json.dumps(info.get('buttons', []), ensure_ascii=False)}")
    except Exception as e:
        log(f"[DEBUG {tag}] 获取页面信息失败: {e}")


def click_first_visible(
    sb,
    xpaths: list,
    timeout: int = 10,
    js_fallback: bool = True,
    require_enabled: bool = False,
    debug_label: str = "",
) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        for xp in xpaths:
            try:
                elems = sb.driver.find_elements(By.XPATH, xp)
                for el in elems:
                    if not el.is_displayed():
                        continue
                    if require_enabled:
                        if not el.is_enabled() or el.get_attribute("disabled") is not None:
                            continue
                    outer = (el.get_attribute("outerHTML") or "")[:180].replace("\n", " ")
                    try:
                        sb.driver.execute_script(
                            "arguments[0].scrollIntoView({block: 'center'});", el
                        )
                        el.click()
                        if debug_label:
                            log(f"[{debug_label}] 原生点击成功: {outer}")
                        return True
                    except Exception as e:
                        if js_fallback:
                            sb.driver.execute_script("arguments[0].click();", el)
                            if debug_label:
                                log(f"[{debug_label}] 原生点击异常({e.__class__.__name__})，改用 JS 点击: {outer}")
                            return True
            except Exception:
                pass
        sb.sleep(0.4)
    return False


def wait_and_click_abrir(sb, ver_xpaths: list, abrir_xpaths: list, round_idx: int):
    for attempt in range(1, 5):
        if is_locked(sb):
            return "locked", list(sb.driver.window_handles)

        orig_handles = list(sb.driver.window_handles)

        # 若弹窗已经打开，直接点 Abrir anuncio
        if click_first_visible(
            sb, abrir_xpaths, timeout=2, debug_label="Abrir(已打开)" if round_idx == 1 else ""
        ):
            return "ok", orig_handles

        # 点击 Ver anuncio (+30 min) 打开弹窗
        if not click_first_visible(
            sb, ver_xpaths, timeout=8, debug_label="Ver anuncio" if round_idx == 1 else ""
        ):
            if is_locked(sb):
                return "locked", orig_handles
            log(f"未找到 'Ver anuncio' 按钮（第 {attempt}/4 次）")
            if attempt == 4:
                save_shot(sb, f"no_ver_btn_r{round_idx}", push_tg=(round_idx == 1))
                return "fail", orig_handles
            sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
            sb.sleep(3)
            continue

        sb.sleep(2)
        if round_idx == 1 and attempt == 1:
            save_shot(sb, "r1_02_after_ver")
            dump_modal_debug(sb, "after_ver")

        orig_handles = list(sb.driver.window_handles)
        if click_first_visible(
            sb, abrir_xpaths, timeout=7, debug_label="Abrir anuncio" if round_idx == 1 else ""
        ):
            return "ok", orig_handles

        log(f"点击 Ver anuncio 后未弹出 'Abrir anuncio'（第 {attempt}/4 次），等待 8 秒并刷新重试...")
        sb.sleep(8)
        sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
        sb.sleep(3)

    save_shot(sb, f"no_abrir_r{round_idx}", push_tg=(round_idx == 1))
    return "fail", list(sb.driver.window_handles)


def watch_ads_loop(sb) -> str:
    sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
    sb.sleep(3)

    current_min = get_remaining_minutes(sb)
    log(f"初始剩余时长: {current_min} min")
    save_shot(sb, "r1_01_page")

    if current_min >= TARGET_MINUTES:
        save_cookies(sb)
        return f"已满 24 小时（当前 {current_min} min），无需观看广告"

    if is_locked(sb):
        save_cookies(sb)
        save_shot(sb, "locked_state")
        return f"当前处于锁定期（剩余 {current_min} min，需 <= 300 min 解锁），直接退出"

    ver_xpaths = [
        '//*[self::button or self::a][contains(normalize-space(.), "Ver anuncio")]',
    ]
    abrir_xpaths = [
        '//*[self::button or self::a][contains(translate(normalize-space(.), "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"), "abrir anuncio")]',
        '//*[self::button or self::a][contains(translate(normalize-space(.), "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"), "brir anuncio")]',
    ]
    continuar_xpaths = [
        '//button[contains(normalize-space(.), "Continuar")]',
        '//a[contains(normalize-space(.), "Continuar")]',
    ]

    fail_streak = 0
    success_count = 0

    for round_idx in range(1, MAX_ROUNDS + 1):
        if current_min >= TARGET_MINUTES:
            log("已刷满 24 小时，结束任务")
            break

        log(f"--- 第 {round_idx} 轮广告（当前 {current_min} min / {TARGET_MINUTES} min）---")

        status, orig_handles = wait_and_click_abrir(sb, ver_xpaths, abrir_xpaths, round_idx)
        main_handle = orig_handles[0]
        if status == "locked":
            log(f"检测到按钮已锁定（当前 {current_min} min），结束任务")
            break
        if status != "ok":
            fail_streak += 1
            if fail_streak >= 3:
                break
            sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
            sb.sleep(3)
            continue

        # 等待新广告标签页弹出，保持开启直到倒计时结束
        new_handles = []
        for _ in range(10):
            new_handles = [h for h in sb.driver.window_handles if h != main_handle]
            if new_handles:
                break
            sb.sleep(0.3)

        sb.driver.switch_to.window(main_handle)
        log(f"广告标签页已打开（数量: {len(new_handles)}），保持开启并等待倒计时解锁 Continuar...")

        if round_idx == 1:
            save_shot(sb, "r1_03_after_abrir")
            dump_modal_debug(sb, "after_abrir")

        sb.sleep(5.5)
        clicked_continue = click_first_visible(
            sb,
            continuar_xpaths,
            timeout=15,
            require_enabled=True,
            debug_label="Continuar" if round_idx == 1 else "",
        )

        if not clicked_continue:
            log("等待超时，'Continuar' 仍未解锁")
            dump_modal_debug(sb, f"continuar_timeout_r{round_idx}")
            save_shot(sb, f"r{round_idx}_04_continuar_timeout", push_tg=(round_idx == 1))
            close_extra_tabs(sb, main_handle)
            fail_streak += 1
            if fail_streak >= 3:
                break
            sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
            sb.sleep(3)
            continue

        closed = close_extra_tabs(sb, main_handle)
        wait_sec = 3 if (current_min + 30 >= TARGET_MINUTES) else 22
        log(f"已点击 Continuar 并关闭 {closed} 个广告页，等待 {wait_sec} 秒后刷新验证...")
        sb.sleep(wait_sec)

        sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
        sb.sleep(3)
        new_min = get_remaining_minutes(sb)
        log(f"刷新后剩余时长: {new_min} min（原 {current_min} min）")

        if new_min > current_min:
            success_count += 1
            fail_streak = 0
            current_min = new_min
        else:
            fail_streak += 1
            log(f"本轮未检测到时长增加（连续失败 {fail_streak}/3）")
            if new_min != -1:
                current_min = new_min
            if fail_streak >= 3:
                save_shot(sb, f"fail_streak_r{round_idx}", push_tg=True)
                break

        if is_locked(sb):
            log("已达到 24 小时上限并进入锁定期，结束任务")
            break

    save_cookies(sb)
    save_shot(sb, "final_state")
    return f"NexCodea 广告任务结束：成功增加 {success_count} 次，最终时长 {current_min} min"


def main() -> None:
    hy2_url = os.getenv("HY2_URL", "").strip()
    cookie_raw = os.getenv("NEXCODEA_COOKIE", "").strip()
    email = os.getenv("NEXCODEA_EMAIL", "").strip()
    password = os.getenv("NEXCODEA_PASSWORD", "").strip()

    sb_proc = None
    try:
        sb_proc = start_singbox(hy2_url)

        chrome_args = [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-popup-blocking",
            "--window-size=1366,900",
        ]
        if sb_proc:
            chrome_args.append(f"--proxy-server=http://{PROXY_HOST}:{PROXY_PORT}")

        with SB(
            uc=True,
            xvfb=True,
            locale_code="es",
            chromium_arg=",".join(chrome_args),
            page_load_strategy="normal",
        ) as sb:
            logged_in = False

            cached_cookies = load_cookies_from_file()
            if cached_cookies:
                logged_in = try_cookie_login(sb, cached_cookies, "缓存 Cookie")

            if not logged_in and cookie_raw:
                secret_cookies = parse_cookies(cookie_raw)
                logged_in = try_cookie_login(sb, secret_cookies, "Secret Cookie")

            if not logged_in:
                logged_in = password_login(sb, email, password)

            if not logged_in:
                msg = "NexCodea 登录失败（Cookie 与账密均未通过），请检查截图"
                log(msg)
                send_tg(msg)
                raise SystemExit(1)

            summary = watch_ads_loop(sb)
            log(summary)
            send_tg(summary)
    finally:
        if sb_proc and sb_proc.poll() is None:
            sb_proc.terminate()
            try:
                sb_proc.wait(timeout=5)
            except Exception:
                sb_proc.kill()


if __name__ == "__main__":
    main()
