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


def dedupe_cookies(cookies: list) -> list:
    by_name = {}
    for c in cookies:
        name = c.get("name", "").strip()
        value = c.get("value", "")
        if not name or not value:
            continue
        domain = c.get("domain", "")
        if name not in by_name or not domain.startswith("."):
            by_name[name] = {
                "name": name,
                "value": value,
                "path": c.get("path", "/"),
            }
    return list(by_name.values())


def parse_cookies(raw: str) -> list:
    raw = raw.strip()
    if not raw:
        return []
    if raw.startswith("[") or raw.startswith("{"):
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        return dedupe_cookies(data)

    cookies = []
    for part in raw.split(";"):
        part = part.strip()
        if "=" in part:
            name, value = part.split("=", 1)
            cookies.append({"name": name.strip(), "value": value.strip(), "path": "/"})
    return dedupe_cookies(cookies)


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
        cleaned = dedupe_cookies(raw_cookies)
        if cleaned:
            COOKIE_FILE.write_text(
                json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            has_remember = any(c["name"].startswith("remember_web") for c in cleaned)
            log(f"已自动保存 {len(cleaned)} 条去重 Cookie 到 {COOKIE_FILE}（含长期登录态: {has_remember}）")
    except Exception as e:
        log(f"保存 Cookie 失败: {e}")


def save_shot(sb, name: str) -> None:
    try:
        sb.save_screenshot(str(SHOT_DIR / f"{name}.png"))
    except Exception:
        pass


def is_logged_in(sb) -> bool:
    url = sb.get_current_url().lower()
    if "/login" in url:
        return False
    body = sb.get_text("body")
    return "Tiempo gratis" in body or "Ver anuncio" in body or "NexCodea Cloud" in body


def has_ver_button(sb) -> bool:
    try:
        elems = sb.driver.find_elements(
            By.XPATH,
            '//*[self::button or self::a][contains(normalize-space(.), "Ver anuncio")]',
        )
        for el in elems:
            if el.is_displayed() and el.is_enabled() and el.get_attribute("disabled") is None:
                return True
    except Exception:
        pass
    return False


def is_locked(sb) -> bool:
    if has_ver_button(sb):
        return False
    body = sb.get_text("body")
    return "Banco lleno" in body or "se desbloquea cuando queden" in body


def try_cookie_login(sb, cookies: list, source_name: str) -> bool:
    cookies = dedupe_cookies(cookies)
    if not cookies:
        return False

    remember_only = [c for c in cookies if c["name"].startswith("remember_web")]
    to_inject = remember_only if remember_only else cookies
    log(f"尝试使用 {source_name} 登录（注入 {len(to_inject)} 条）...")

    try:
        sb.uc_open_with_reconnect(LOGIN_URL, reconnect_time=4)
        sb.sleep(2)
        sb.delete_all_cookies()
        for c in to_inject:
            sb.add_cookie({"name": c["name"], "value": c["value"], "path": "/"})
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
        save_shot(sb, "login_failed")
        return False

    sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
    sb.sleep(3)
    ok = is_logged_in(sb)
    if ok:
        log("邮箱密码登录成功")
        save_cookies(sb)
    else:
        save_shot(sb, "login_failed_after_redirect")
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


def click_first_visible(
    sb,
    xpaths: list,
    timeout: int = 10,
    js_fallback: bool = True,
    require_enabled: bool = False,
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
                    try:
                        sb.driver.execute_script(
                            "arguments[0].scrollIntoView({block: 'center'});", el
                        )
                        el.click()
                        return True
                    except Exception:
                        if js_fallback:
                            sb.driver.execute_script("arguments[0].click();", el)
                            return True
            except Exception:
                pass
        sb.sleep(0.4)
    return False


def wait_modal_ready(sb, timeout: int = 8) -> str:
    end = time.time() + timeout
    while time.time() < end:
        try:
            state = sb.driver.execute_script(
                """
                const body = document.body.innerText || '';
                if (body.includes('Ocurrió un error')) return 'ad_error';
                const a = document.querySelector('#nc-free-open');
                if (a && a.offsetParent !== null) {
                    const href = (a.getAttribute('href') || '').trim();
                    if (href && href !== '#' && href.startsWith('http')) return 'ready';
                }
                return 'waiting';
                """
            )
            if state in ("ready", "ad_error"):
                return state
        except Exception:
            pass
        sb.sleep(0.4)
    return "timeout"


def wait_and_click_abrir(sb, ver_xpaths: list, abrir_xpaths: list, round_idx: int):
    for attempt in range(1, 5):
        if is_locked(sb):
            return "locked", list(sb.driver.window_handles)

        if not click_first_visible(sb, ver_xpaths, timeout=8, require_enabled=True):
            if is_locked(sb):
                return "locked", list(sb.driver.window_handles)
            log(f"未找到 'Ver anuncio' 按钮（第 {attempt}/4 次）")
            if attempt == 4:
                save_shot(sb, f"no_ver_btn_r{round_idx}")
                return "fail", list(sb.driver.window_handles)
            sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
            sb.sleep(3)
            continue

        modal_state = wait_modal_ready(sb, timeout=8)
        if modal_state == "ad_error":
            log(f"弹窗提示 'Ocurrió un error'（第 {attempt}/4 次）")
            save_shot(sb, f"ad_error_r{round_idx}_a{attempt}")
            if attempt >= 2:
                return "ad_error", list(sb.driver.window_handles)
            sb.sleep(5)
            sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
            sb.sleep(3)
            continue

        orig_handles = list(sb.driver.window_handles)
        if click_first_visible(sb, abrir_xpaths, timeout=6):
            return "ok", orig_handles

        log(f"未成功点击 'Abrir anuncio'（第 {attempt}/4 次），等待 8 秒并刷新重试...")
        sb.sleep(8)
        sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
        sb.sleep(3)

    save_shot(sb, f"no_abrir_r{round_idx}")
    return "fail", list(sb.driver.window_handles)


def watch_ads_loop(sb, used_cookie_login: bool) -> str:
    sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
    sb.sleep(3)

    current_min = get_remaining_minutes(sb)
    log(f"初始剩余时长: {current_min} min")

    if current_min >= TARGET_MINUTES:
        save_cookies(sb)
        return f"已满 24 小时（当前 {current_min} min），无需观看广告"

    if is_locked(sb):
        save_cookies(sb)
        save_shot(sb, "locked_state")
        return f"当前处于锁定期（剩余 {current_min} min，按钮未解锁），直接退出"

    ver_xpaths = [
        '//*[self::button or self::a][contains(normalize-space(.), "Ver anuncio")]',
    ]
    abrir_xpaths = [
        '//*[@id="nc-free-open"]',
        '//*[self::button or self::a][contains(translate(normalize-space(.), "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"), "abrir anuncio")]',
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
        if status == "ad_error":
            if used_cookie_login and success_count == 0:
                log("Cookie 登录后广告接口报错，准备回退邮箱密码重新登录...")
                return "NEED_RELOGIN"
            fail_streak += 1
            if fail_streak >= 3:
                break
            sb.sleep(10)
            sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
            sb.sleep(3)
            continue
        if status != "ok":
            fail_streak += 1
            if fail_streak >= 3:
                break
            sb.uc_open_with_reconnect(ADS_URL, reconnect_time=4)
            sb.sleep(3)
            continue

        new_handles = []
        for _ in range(12):
            new_handles = [h for h in sb.driver.window_handles if h != main_handle]
            if new_handles:
                break
            sb.sleep(0.3)

        sb.driver.switch_to.window(main_handle)
        log(f"广告标签页已打开（数量: {len(new_handles)}），等待 5 秒倒计时解锁 Continuar...")

        sb.sleep(5.5)
        clicked_continue = click_first_visible(
            sb, continuar_xpaths, timeout=15, require_enabled=True
        )

        if not clicked_continue:
            log("等待超时，'Continuar' 仍未解锁")
            save_shot(sb, f"continuar_timeout_r{round_idx}")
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
                save_shot(sb, f"fail_streak_r{round_idx}")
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
            used_cookie_login = False

            cached_cookies = load_cookies_from_file()
            if cached_cookies:
                logged_in = try_cookie_login(sb, cached_cookies, "缓存 Cookie")
                used_cookie_login = logged_in

            if not logged_in and cookie_raw:
                secret_cookies = parse_cookies(cookie_raw)
                logged_in = try_cookie_login(sb, secret_cookies, "Secret Cookie")
                used_cookie_login = logged_in

            if not logged_in:
                logged_in = password_login(sb, email, password)
                used_cookie_login = False

            if not logged_in:
                msg = "NexCodea 登录失败（Cookie 与账密均未通过），请检查截图"
                log(msg)
                send_tg(msg)
                raise SystemExit(1)

            summary = watch_ads_loop(sb, used_cookie_login=used_cookie_login)
            if summary == "NEED_RELOGIN":
                if password_login(sb, email, password):
                    summary = watch_ads_loop(sb, used_cookie_login=False)
                else:
                    summary = "NexCodea Cookie 接口报错，且回退邮箱密码登录失败"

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
