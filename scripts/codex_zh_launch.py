"""用原版 Codex 桌面版启动，并在渲染进程挂载前把 Statsig 层参数 enable_i18n 打通。

不改任何文件：只是给原版 exe 加 --remote-debugging-port，启动后连 CDP，
在页面里注入补丁（getLayer("72216192").get("enable_i18n") -> true）。
配合 config.toml 里的 [desktop] localeOverride = "zh-CN" 即可得到中文界面。

用法：
    python codex_zh_launch.py        # 未运行 -> 启动原版并注入；已由本启动器启动 -> 只重新注入

版本自适应：每次运行都会重新解析 WindowsApps 下的 OpenAI.Codex_*（取最高版本），
App 路径自动发现；更新后先检查补丁目标，再核验开关与真实导航，失败会报告而非静默成功。
"""
import asyncio, glob, json, os, re, subprocess, time, traceback, urllib.request
from inspect import signature
import websockets

PORT = 0                      # 运行时决定：新启动用系统分配端口，已有实例用探测到的端口
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTPUT = os.path.join(PROJECT_ROOT, "output")
LOG_DIR = os.path.join(OUTPUT, "logs")
BACKUP_DIR = os.path.join(OUTPUT, "backups")
os.makedirs(LOG_DIR, exist_ok=True)
os.makedirs(BACKUP_DIR, exist_ok=True)
PORT_FILE = os.path.join(LOG_DIR, "cdp_port.txt")
LOG = os.path.join(LOG_DIR, "launch.log")


def log(msg):
    """pythonw 下没有控制台，出问题只能靠日志排查。"""
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + str(msg) + "\n")
    except Exception:
        pass


def find_exe():
    """取当前已注册的 MSIX 包目录（WindowsApps 不能列目录，只能问 Appx）。"""
    global _FAM
    ps = ("$p = Get-AppxPackage -Name OpenAI.Codex | Sort-Object Version | Select-Object -Last 1; "
          "if ($p) { @{exe=(Join-Path $p.InstallLocation 'app\\ChatGPT.exe'); family=$p.PackageFamilyName} | ConvertTo-Json -Compress }")
    try:
        out = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps],
                             capture_output=True, text=True, timeout=40, creationflags=0x08000000)
        package = json.loads(out.stdout or "null")
        if out.returncode == 0 and isinstance(package, dict) and os.path.isfile(package.get("exe", "")):
            _FAM = package.get("family") or None
            return package["exe"]
    except Exception:
        pass
    for root in dict.fromkeys([os.environ.get("ProgramFiles", r"C:\Program Files"),
                               os.environ.get("ProgramW6432", r"C:\Program Files")]):
        pat = os.path.join(root, "WindowsApps", "OpenAI.Codex_*", "app", "ChatGPT.exe")
        hits = glob.glob(pat)
        if hits:
            def ver(x):
                m = re.search(r"OpenAI\.Codex_([0-9.]+)_", x)
                return tuple(int(i) for i in m.group(1).split(".")) if m else (0,)
            return max(hits, key=ver)
    return None


EXE = None  # 延迟发现：导入模块/运行测试不应启动系统探测。
REQUIRED_GATES = ("1506311413", "410065390", "410262010", "3085093835")
ACTIVE_FEATURES = {"computer_use", "browser_use_external", "browser_use", "layout", "i18n"}
FEATURE_POLICY = {}
PATCH_VERSION = "layout-v1"
REPORT = os.path.join(LOG_DIR, "verification.json")
REPAIR_REPORT = None


def verification_failures(state, check_guardian=True):
    """功能开关与真实导航同时成立才通过，不能只凭注入标记自证成功。"""
    failures = []
    keys = ["patched"]
    if "i18n" in ACTIVE_FEATURES:
        keys.append("enable_i18n")
    if "layout" in ACTIVE_FEATURES:
        keys.extend(("officialLayout", "navigation", "settingsEntry"))
    for key in keys:
        if state.get(key) is not True:
            failures.append(key)
    if "i18n" in ACTIVE_FEATURES and (not str(state.get("lang", "")).lower().startswith("zh") or state.get("cjk", 0) < 20):
        failures.append("chinese-rendering")
    for gate in REQUIRED_GATES:
        if state.get("gates", {}).get(gate) is not True:
            failures.append("gate:" + gate)
    if check_guardian and "guardian_approval" in ACTIVE_FEATURES:
        guardian = state.get("guardian_approval", {})
        official = guardian.get("status") == "ready" and guardian.get("official_publication") == "passed"
        local = guardian.get("status") == "ready-local" and guardian.get("local_override") == "passed"
        if not (official or local):
            failures.append("guardian-publication")
    return failures


def write_report(report, path=None):
    """不记录正文、账号或配置；原子替换，避免失败后残留上次成功报告。"""
    from pathlib import Path
    paths = [path or REPORT]
    if path is None and REPAIR_REPORT is not None:
        paths.append(REPAIR_REPORT)
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    for destination in paths:
        target = Path(destination)
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(payload, encoding="utf-8")
        os.replace(temporary, target)


def component_diagnostics():
    """Separate inventory from gate verification; never start tools or mutate config."""
    try:
        from runtime_diagnostics import collect
        return collect()
    except Exception as error:
        log("组件诊断不可用：" + type(error).__name__)
        return {"verification_scope": "local-inventory-not-tool-execution",
                "warnings": ["diagnostics-unavailable"], "status": "unavailable"}


class CdpSession:
    def __init__(self, ws):
        self.ws = ws
        self.sequence = 0

    async def call(self, method, params=None, timeout=15):
        self.sequence += 1
        request_id = self.sequence
        await self.ws.send(json.dumps({"id": request_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            message = json.loads(await asyncio.wait_for(self.ws.recv(), max(0.01, deadline - time.monotonic())))
            if message.get("id") != request_id:
                continue
            if "error" in message:
                raise RuntimeError(f"CDP {method}: {message['error']}")
            return message.get("result", {})

    async def evaluate(self, expression, await_promise=False, timeout=15):
        result = await self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                                      "awaitPromise": await_promise}, timeout=timeout)
        if result.get("exceptionDetails"):
            raise RuntimeError("JavaScript: " + str(result["exceptionDetails"]))
        return result.get("result", {}).get("value")

async def probe_guardian(rpc, verify_only=False, timeout=45):
    """Apply a local feature default without requiring Statsig connectivity."""
    from pathlib import Path
    try:
        source = (Path(PROJECT_ROOT) / "assets" / "guardian_approval.js").read_text(encoding="utf-8")
        expression = source + "(" + json.dumps({"refresh": False,
                                                "installLocalOverride": not verify_only,
                                                "timeoutMs": max(1, int(timeout * 1000))}) + ")"
        result = await rpc.evaluate(expression, await_promise=True, timeout=timeout + 1)
        if not isinstance(result, dict):
            raise ValueError("invalid guardian result")
        return result
    except Exception:
        # Do not copy CDP/SDK exceptions into reports: they can contain private data.
        return {"status": "unavailable", "reason": "guardian-probe-unavailable",
                "official_publication": "not-probed", "menu_visibility": "not-probed",
                "risk_review_service": "not-probed"}


PATCH = r"""
(() => {
  const LAYER = "72216192";
  // 只覆盖已验证的功能：CU / 两类浏览器操控 / 官方 rail 导航。
  // 国内无法连接 Statsig 时布局回退 legacy；无需伪造登录或修改 DOM/CSS。
  const GATES = ["1506311413", "410065390", "410262010", "3085093835"];
  if (window.__zhPatchVersion === "layout-v1") { return "already"; }
  window.__zhApplied = true;
  window.__zhPatchVersion = "layout-v1";
  let ns = window.__STATSIG__;
  function fakeGate(s) {
    return { name: s, value: true, ruleID: "local", ruleIDString: "local",
             details: { reason: "override" }, evaluationDetails: { reason: "override" } };
  }
  function installOverride(inst) {
    if (!inst || inst.__zhOA === "layout-v1") return;
    const previous = inst.overrideAdapter;
    const delegate = (method, args) => typeof previous?.[method] === "function"
      ? previous[method].apply(previous, args) : null;
    inst.overrideAdapter = {
      getGateOverride: function (gate, ...rest) {
        var n = gate && gate.name;
        if (GATES.indexOf(String(n)) >= 0) return fakeGate(String(n));
        return delegate("getGateOverride", [gate, ...rest]);
      },
      getDynamicConfigOverride: function (...args) { return delegate("getDynamicConfigOverride", args); },
      getExperimentOverride: function (...args) { return delegate("getExperimentOverride", args); },
      getLayerOverride: function (...args) { return delegate("getLayerOverride", args); },
      getParameterStoreOverride: function (...args) { return delegate("getParameterStoreOverride", args); },
    };
    inst.__zhOA = "layout-v1";
    try { inst._memoCache = {}; } catch (e) {}
  }
  function patchProto(p) {
    if (!p || p.__zhPatched || typeof p.get !== "function") return;
    const og = p.get;
    p.get = function (k, d) {
      if (this && this.name === LAYER && k === "enable_i18n") return true;
      return og.call(this, k, d);
    };
    p.__zhPatched = true;
  }
  function patchNs(v) {
    if (!v) return;
    try {
      const C = v.StatsigClient;
      if (C && C.prototype) {
        if (typeof C.prototype.getLayer === "function" && !C.prototype.__zhGL) {
          const ogL = C.prototype.getLayer;
          C.prototype.getLayer = function (name, fb, opts) {
            const l = ogL.call(this, name, fb, opts);
            try { l && patchProto(Object.getPrototypeOf(l)); } catch (e) {}
            return l;
          };
          C.prototype.__zhGL = true;
        }
        patchProto(C.prototype);
      }
      const inst = v.firstInstance;
      if (inst) installOverride(inst);
      if (inst && typeof inst.getLayer === "function" && !inst.__zh) {
        const ogI = inst.getLayer.bind(inst);
        inst.getLayer = function (name, fb, opts) {
          const l = ogI(name, fb, opts);
          if (name === LAYER && l && typeof l.get === "function" && !l.__zh) {
            const g = l.get.bind(l);
            l.get = function (k, d) { return k === "enable_i18n" ? true : g(k, d); };
            l.__zh = true;
          }
          return l;
        };
        inst.__zh = true;
      }
    } catch (e) {}
  }
  try {
    Object.defineProperty(window, "__STATSIG__", {
      configurable: true,
      get() { if (ns) patchNs(ns); return ns; },
      set(v) { ns = v; patchNs(v); },
    });
  } catch (e) {}
  const iv = setInterval(() => { if (ns) patchNs(ns); }, 100);
  setTimeout(() => clearInterval(iv), 120000);
})();
"""

STATE = r"""
(() => {
  const t = document.body.textContent || "";
  let ok = null, officialLayout = false;
  try {
    const c = window.__STATSIG__.firstInstance;
    ok = c.getLayer("72216192", {}).get("enable_i18n", false);
    officialLayout = c.getFeatureGate("3085093835").value === true;
  } catch (e) { ok = "no-client"; }
  const gates = {};
  for (const id of ["1506311413", "410065390", "410262010", "3085093835"]) {
    try { gates[id] = window.__STATSIG__.firstInstance.getFeatureGate(id).value === true; }
    catch (_) { gates[id] = false; }
  }
  const buttons = [...document.querySelectorAll("button")].filter(b => b.getClientRects().length > 0);
  const label = b => (b.textContent || "").trim();
  const navigation = ["首页", "探索"].every(s => buttons.some(b => label(b) === s));
  const settingsEntry = buttons.some(b => /个人资料|profile/i.test(b.getAttribute("aria-label") || ""));
  return JSON.stringify({ patched: window.__zhApplied === true, enable_i18n: ok, officialLayout, gates, navigation, settingsEntry, lang: document.documentElement.lang, cjk: (t.match(/[\u4e00-\u9fff]/g) || []).length, len: t.length });
})()
"""


PATCH_TEMPLATE = PATCH
STATE_TEMPLATE = STATE


def configure_features(asar):
    """Rediscover every launch; unsupported/ambiguous roles pass through to vendor defaults."""
    import hashlib
    from repair_codex import discover, renderer_sources, ROLES
    global PATCH, STATE, REQUIRED_GATES, ACTIVE_FEATURES, FEATURE_POLICY, PATCH_VERSION
    found, _ = discover(renderer_sources(asar))
    FEATURE_POLICY = {role: {"mode": "override" if role in found else "official-default",
                              "id": found.get(role),
                              "reason": "unique-structural-match" if role in found else
                                        "missing-or-ambiguous-structure; not proof of feature removal"}
                      for role in ROLES}
    FEATURE_POLICY["guardian_approval"].update({
        "verification_scope": "rollout-gate-and-effective-local-default",
        "official_publication": "not-probed",
        "menu_visibility": "not-probed",
        "risk_review_service": "not-probed",
        "note": "Local feature default works without Statsig; permissions and real risk review remain official.",
    })
    ACTIVE_FEATURES = set(found)
    REQUIRED_GATES = tuple(found[role] for role in ROLES if role != "i18n" and role in found)
    PATCH_VERSION = "policy-v3-" + hashlib.sha256(json.dumps(found, sort_keys=True).encode()).hexdigest()[:16]
    gates = json.dumps(list(REQUIRED_GATES))
    PATCH = re.sub(r'const GATES = \[.*?\];', lambda _: 'const GATES = ' + gates + ';', PATCH_TEMPLATE)
    PATCH = re.sub(r'const LAYER = "\d+";', lambda _: 'const LAYER = ' + json.dumps(found.get("i18n", "")) + ';', PATCH)
    PATCH = PATCH.replace('"layout-v1"', json.dumps(PATCH_VERSION))
    STATE = re.sub(r'for \(const id of \[.*?\]\)', lambda _: 'for (const id of ' + gates + ')', STATE_TEMPLATE)
    STATE = STATE.replace('"72216192"', json.dumps(found.get("i18n", "")))
    STATE = STATE.replace('"3085093835"', json.dumps(found.get("layout", "")))
    for role, policy in FEATURE_POLICY.items():
        log(role + ": " + policy["mode"] + " (" + policy["reason"] + ")")
    return FEATURE_POLICY





# Windows 系统代理可能连 127.0.0.1 也转发。仅本机 CDP 直连。
_CDP_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def connect_cdp(url, **options):
    # Older websockets releases connect directly and do not accept proxy=.
    if "proxy" in signature(websockets.connect).parameters:
        options["proxy"] = None
    return websockets.connect(url, **options)


def cdp_alive(port, timeout=1.0):
    try:
        with _CDP_HTTP.open(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            json.load(r)
        return True
    except Exception:
        return False


_FAM = None


def pkg_family():
    """包族名（带哈希的那个），用来定位 MSIX 的 LocalCache 目录。"""
    global _FAM
    if _FAM is None:
        try:
            ps = ("(Get-AppxPackage -Name OpenAI.Codex | Sort-Object Version | Select-Object -Last 1)"
                  ".PackageFamilyName")
            _FAM = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps],
                                  capture_output=True, text=True, timeout=40,
                                  creationflags=0x08000000).stdout.strip()
        except Exception:
            _FAM = ""
    return _FAM


def devtools_files(fam):
    """候选路径全部检查，不因父目录存在而认定端口文件就在那里。"""
    local = os.environ.get("LOCALAPPDATA", "")
    base = os.path.join(local, "Packages", fam, "LocalCache")
    return [
        os.path.join(base, "Roaming", "Codex", "web", "Codex", "DevToolsActivePort"),
        os.path.join(base, "Roaming", "Codex", "DevToolsActivePort"),
        os.path.join(os.environ.get("APPDATA", ""), "Codex", "web", "Codex", "DevToolsActivePort"),
        os.path.join(os.path.expanduser("~"), ".codex", "DevToolsActivePort"),
    ]


def read_devtools_port(path):
    try:
        with open(path, encoding="utf-8") as f:
            first = f.readline().strip()
        return int(first) if first.isdigit() and 0 < int(first) < 65536 else None
    except Exception:
        return None





def find_existing_cdp():
    """已经有一个带调试端口的实例在跑 → 返回它的端口（优先上次记录 / DevToolsActivePort）。"""
    cands = []
    try:
        with open(PORT_FILE, encoding="utf-8") as f:
            cands.append(int(f.read().strip()))
    except Exception:
        pass
    fam = pkg_family()
    for path in devtools_files(fam):
        p = read_devtools_port(path)
        if p:
            cands.append(p)
    seen = set()
    for p in cands:
        if p in seen:
            continue
        seen.add(p)
        if page_ws(p):
            return p
    return None


def save_port(p):
    try:
        with open(PORT_FILE, "w", encoding="utf-8") as f:
            f.write(str(p))
    except Exception:
        pass


def page_ws(port=None):
    try:
        selected = PORT if port is None else port
        with _CDP_HTTP.open(f"http://127.0.0.1:{selected}/json/list", timeout=1) as response:
            targets = json.load(response)
    except Exception:
        return None
    if not isinstance(targets, list):
        return None
    for target in targets:
        if (isinstance(target, dict) and target.get("type") == "page"
                and str(target.get("url", "")).startswith("app://")
                and isinstance(target.get("webSocketDebuggerUrl"), str)
                and target["webSocketDebuggerUrl"].startswith(f"ws://127.0.0.1:{selected}/")):
            return target["webSocketDebuggerUrl"]
    return None


def codex_running():
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command",
             "(Get-Process ChatGPT -ErrorAction SilentlyContinue | Measure-Object).Count"],
            capture_output=True, text=True, timeout=20, creationflags=0x08000000)
        return int((out.stdout or "0").strip() or 0) > 0
    except Exception:
        return False


def kill_codex():
    """结束当前所有 Codex 进程（必须带 /T，否则子进程会留着并继承调试端口句柄 → 僵尸监听）。"""
    try:
        subprocess.run(["taskkill", "/F", "/T", "/IM", "ChatGPT.exe"],
                       capture_output=True, creationflags=0x08000000)
    except Exception:
        pass
    for _ in range(6):
        time.sleep(2)
        if not codex_running():
            return True
    return not codex_running()


CONFIG = os.path.join(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"), "config.toml")
PLUGIN_BY_FEATURE = {
    "computer_use": "computer-use",
    "browser_use_external": "chrome",
    "browser_use": "browser",
}


def ensure_config(active_features=None):
    """CC Switch 切换供应商时会用自己那份最小模板整份覆盖 config.toml，
    把 [desktop] localeOverride / 插件 enabled / marketplace 一起冲掉。
    这里在启动前按需把这些项补回来（幂等；改动前备份；改完先做 TOML 校验）。"""
    from codecs import BOM_UTF8
    from pathlib import Path

    path = Path(CONFIG)
    try:
        before = path.read_bytes()
    except FileNotFoundError:
        return "没有 config.toml，跳过"
    src = before.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    orig = src
    active = ACTIVE_FEATURES if active_features is None else set(active_features)
    mp = os.path.join(os.path.dirname(CONFIG), ".tmp", "bundled-marketplaces", "openai-bundled")
    plugins = [name + "@openai-bundled" for role, name in PLUGIN_BY_FEATURE.items() if role in active
               and (role != "browser_use" or os.path.isfile(os.path.join(
                   mp, "plugins", name, ".codex-plugin", "plugin.json")))]
    fixes = ["移除 UTF-8 BOM"] if before.startswith(BOM_UTF8) else []

    import tomllib
    from copy import deepcopy
    parsed = tomllib.loads(src)  # 原配置非法时立即停止，不在损坏的配置上继续修补。
    expected = deepcopy(parsed)

    def section(*path):
        parts = []
        for part in path:
            forms = [re.escape(json.dumps(part)), re.escape("'" + part + "'")]
            if re.fullmatch(r"[A-Za-z0-9_-]+", part):
                forms.append(re.escape(part))
            parts.append("(?:" + "|".join(forms) + ")")
        header = r"[ \t]*\.[ \t]*".join(parts)
        return re.search(r"(?ms)^[ \t]*\[[ \t]*" + header +
                         r"[ \t]*\][ \t]*(?:#[^\n]*)?(?:\n|\Z)(.*?)(?=^[ \t]*\[|\Z)", src)

    # Explicit user opt-outs are permissions, not missing configuration.
    plugins = [plug for plug in plugins
               if parsed.get("plugins", {}).get(plug, {}).get("enabled") is not False]
    if "i18n" in active and parsed.get("desktop", {}).get("localeOverride") != "zh-CN":
        desktop = section("desktop")
        if desktop:
            body = desktop.group(1)
            if re.search(r"(?m)^[ \t]*localeOverride[ \t]*=", body):
                body = re.sub(r"(?m)^[ \t]*localeOverride[ \t]*=.*$", 'localeOverride = "zh-CN"', body, count=1)
            else:
                body = 'localeOverride = "zh-CN"\n' + body
            separator = "" if src[:desktop.start(1)].endswith("\n") else "\n"
            src = src[:desktop.start(1)] + separator + body + src[desktop.end(1):]
        else:
            src = src.rstrip("\n") + '\n\n[desktop]\nlocaleOverride = "zh-CN"\n'
        fixes.append("localeOverride=zh-CN")
        expected.setdefault("desktop", {})["localeOverride"] = "zh-CN"

    for plug in plugins:
        if parsed.get("plugins", {}).get(plug, {}).get("enabled") is True:
            continue
        hdr = '[plugins."%s"]' % plug
        m = section("plugins", plug)
        expected.setdefault("plugins", {}).setdefault(plug, {})["enabled"] = True
        if not m:
            src = src.rstrip("\n") + "\n\n" + hdr + "\nenabled = true\n"
            fixes.append(plug + " 整段缺失->补回")
            continue
        body = m.group(1)
        if re.search(r"(?m)^[ \t]*enabled[ \t]*=", body):
            new_body = re.sub(r"(?m)^[ \t]*enabled[ \t]*=.*$", "enabled = true", body, count=1)
        else:
            new_body = "enabled = true\n" + body
        if new_body != body:
            separator = "" if src[:m.start(1)].endswith("\n") else "\n"
            src = src[:m.start(1)] + separator + new_body + src[m.end(1):]
            fixes.append(plug + " -> enabled=true")

    if plugins and "openai-bundled" not in parsed.get("marketplaces", {}) and os.path.isdir(mp):
        src = (src.rstrip("\n") + "\n\n[marketplaces.openai-bundled]\nsource_type = \"local\"\n"
               "source = '\\\\?\\" + mp + "'\n")
        fixes.append("marketplaces.openai-bundled 补回")
        expected.setdefault("marketplaces", {})["openai-bundled"] = {
            "source_type": "local", "source": "\\\\?\\" + mp}

    if src == orig and not fixes:
        if re.search(r"(?m)^\s*requires_openai_auth\s*=\s*true\s*$", src):
            return "配置完好，无需修补（注意：requires_openai_auth = true，启动后可能停在登录页）"
        return "配置完好，无需修补"

    if tomllib.loads(src) != expected:
        raise ValueError("Unsupported configuration layout; unrelated settings would change, so configuration was preserved")

    if path.read_bytes() != before:
        raise RuntimeError("配置在修补期间发生变化，请重试")
    (Path(BACKUP_DIR) / "config.toml.bak-codexzh").write_bytes(before)
    temporary = path.with_name(path.name + ".tmp-codexzh")
    try:
        temporary.write_bytes(src.encode("utf-8"))
        if path.read_bytes() != before:
            raise RuntimeError("配置在写入前发生变化，请重试")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return "已修补: " + ", ".join(fixes)


def spawn_app():
    """优先用 AppX 激活启动，保留官方 MSIX 包身份，
    同时把 --remote-debugging-port 作为激活参数传进去。失败则回退为直接起 exe。"""
    try:
        import importlib.util
        here = os.path.dirname(os.path.abspath(__file__))
        spec = importlib.util.spec_from_file_location("activate_codex",
                                                      os.path.join(here, "activate_codex.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fam = pkg_family()
        if fam:
            hr, pid = mod.activate(fam + "!App", f"--remote-debugging-port={PORT}")
            log(f"AppX 激活 hr=0x{hr & 0xFFFFFFFF:08X} pid={pid}")
            if hr == 0 and pid:
                return "activation"
    except Exception:
        log("AppX 激活失败，回退直接启动:\n" + traceback.format_exc())
    env = dict(os.environ, CODEX_ELECTRON_ENABLE_WINDOWS_COMPUTER_USE="1")
    subprocess.Popen([EXE, f"--remote-debugging-port={PORT}"], env=env, close_fds=True)
    return "popen"


async def wait_for_page(timeout=120):
    """Bound startup by wall time, and stop if the application has exited."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        url = await asyncio.to_thread(page_ws)
        if url:
            return url
        if not await asyncio.to_thread(codex_running):
            raise RuntimeError('Codex 在页面创建前退出。请检查配置和最新应用日志；WSL 模式尤其需检查模型目录路径。')
        await asyncio.sleep(0.5)
    raise RuntimeError('Codex 仍在运行，但未在限定时间内创建 app:// 页面。请检查最新应用日志。')


async def wait_for_verification(rpc, verify_only):
    deadline = time.monotonic() + (5 if verify_only else 120)
    state = {}
    guardian = None
    while time.monotonic() < deadline:
        state = json.loads(await rpc.evaluate(STATE) or "{}")
        if not verification_failures(state, check_guardian=False):
            remaining = deadline - time.monotonic()
            if "guardian_approval" in ACTIVE_FEATURES and remaining > 0:
                guardian = await probe_guardian(rpc, verify_only=verify_only, timeout=min(10, remaining))
                state["guardian_approval"] = guardian
            if not verification_failures(state):
                break
        await asyncio.sleep(min(1, max(0, deadline - time.monotonic())))
    if guardian is not None:
        state["guardian_approval"] = guardian
    return state, verification_failures(state)


async def main(verify_only=False, repair_asar=None):
    global PORT, EXE
    EXE = await asyncio.to_thread(find_exe)
    if not EXE:
        raise RuntimeError("没找到 OpenAI.Codex 安装目录")
    asar = os.path.join(os.path.dirname(EXE), "resources", "app.asar")
    if repair_asar is not None and os.path.normcase(os.path.realpath(asar)) != os.path.normcase(os.path.realpath(repair_asar)):
        raise RuntimeError("扫描后 Codex 安装包已变化，请重新运行修复。")
    await asyncio.to_thread(configure_features, asar)
    if not verify_only:
        from startup_health import repair_catalog_path
        catalog = repair_catalog_path(CONFIG, BACKUP_DIR)
        if catalog['changed']:
            log('已将 Windows 模型目录改为 CODEX_HOME 相对路径；备份：' + catalog['backup'])
        from runtime_diagnostics import repair_session_config
        cleanup = repair_session_config(CONFIG)
        if cleanup['changed']:
            log('已清理 node_repl 持久化会话引用；备份：' + cleanup['backup'])
        log(ensure_config(ACTIVE_FEATURES))
    existing = await asyncio.to_thread(find_existing_cdp)
    if existing and not verify_only:
        PORT = existing
        target = await asyncio.to_thread(page_ws)
        if target:
            async with connect_cdp(target, close_timeout=3) as probe:
                version = await CdpSession(probe).evaluate("window.__zhPatchVersion || null")
            if version and version != PATCH_VERSION:
                # Old prototype wrappers cannot safely be unpatched in-place.
                if not await asyncio.to_thread(kill_codex):
                    raise RuntimeError("策略变化，必须完全退出 Codex 才能恢复官方默认行为")
                existing = None
    if existing:
        PORT = existing
        log(f"连接已有 Codex 调试端口 {PORT}")
    elif verify_only:
        raise RuntimeError("没有可核验的 Codex 调试实例；请先通过启动器打开")
    else:
        if await asyncio.to_thread(codex_running):
            log("无调试端口的实例：结束进程树后重新启动")
            if not await asyncio.to_thread(kill_codex):
                raise RuntimeError("无法结束 Codex，请手动完全退出后重试")
        paths = devtools_files(await asyncio.to_thread(pkg_family))
        for path in [PORT_FILE, *paths]:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        PORT = 0
        log("启动方式: " + await asyncio.to_thread(spawn_app))
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            for path in paths:
                p = read_devtools_port(path)
                if p and await asyncio.to_thread(cdp_alive, p):
                    PORT = p
                    break
            if PORT:
                break
            await asyncio.sleep(0.5)
        if not PORT:
            raise RuntimeError("120 秒内未找到真实调试端口；不再猜测未监听的固定端口")
    save_port(PORT)
    url = await wait_for_page()
    async with connect_cdp(url, max_size=64 * 1024 * 1024, close_timeout=3) as ws:
        rpc = CdpSession(ws)
        await rpc.call("Page.enable")
        if not verify_only:
            await rpc.call("Page.addScriptToEvaluateOnNewDocument", {"source": PATCH})
            await rpc.evaluate(PATCH)
        state, failures = await wait_for_verification(rpc, verify_only)
        if "guardian_approval" in state:
            FEATURE_POLICY["guardian_approval"].update(state["guardian_approval"])
        write_report({"status": "failed" if failures else "passed",
                      "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "app_path": EXE, "port": PORT, "state": state, "features": FEATURE_POLICY,
                      "components": await asyncio.to_thread(component_diagnostics),
                      "verification_scope": "active-overrides-and-effective-local-default",
                      "failures": failures})
        if failures:
            detail = state.get("guardian_approval", {}).get("reason", "not-probed")
            raise RuntimeError("核验失败：" + ", ".join(failures) +
                               ("；帮我批准的本地功能覆盖未就绪：" + detail if "guardian-publication" in failures else "") +
                               "；请查看 " + REPORT)
        log("核验通过：" + json.dumps(state, ensure_ascii=False))


def entry():
    global REPAIR_REPORT
    import argparse
    import ctypes
    parser = argparse.ArgumentParser(description="Codex 中文/CU/官方导航启动与核验")
    parser.add_argument("--verify-only", action="store_true", help="只读核验，不注入、不修配置、不启动应用")
    parser.add_argument("--repair", nargs=2, metavar=("ASAR", "REPORT"), help=argparse.SUPPRESS)
    options = parser.parse_args()
    repair_asar, REPAIR_REPORT = options.repair or (None, None)
    # 普通启动去重，自动修复则等待当前启动器释放所有权后进行自己的核验。
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    kernel.WaitForSingleObject.restype = ctypes.c_ulong
    kernel.ReleaseMutex.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateMutexW(None, False, "Local\\CodexZhLauncher")
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    acquired = False
    try:
        wait = kernel.WaitForSingleObject(handle, 180_000 if options.repair else 0)
        if wait == 258:  # WAIT_TIMEOUT
            if options.repair:
                write_report({"status": "failed", "error": "等待正在运行的启动器超时，请稍后重试。"}, REPAIR_REPORT)
                return 1
            log("已有启动器正在执行，本次退出")
            return 0
        if wait not in (0, 0x80):  # WAIT_OBJECT_0 / WAIT_ABANDONED
            raise ctypes.WinError(ctypes.get_last_error())
        acquired = True
        write_report({"status": "checking", "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "components": {"status": "pending"}})
        log("---- 开始核验 ----")
        asyncio.run(main(options.verify_only, repair_asar))
        log("---- 结束（CDP 客户端已断开，无常驻守卫） ----")
        return 0
    except Exception as error:
        log("失败: " + repr(error) + "\n" + traceback.format_exc())
        # 保留 main 写入的详细失败状态；其他异常也不能残留 passed。
        try:
            with open(REPORT, encoding="utf-8") as stream:
                report = json.load(stream)
            report.update(status="failed", error=str(error))
            write_report(report)
        except Exception:
            pass
        if not options.verify_only and not options.repair:
            ctypes.windll.user32.MessageBoxW(None, str(error), "Codex 启动/兼容性核验失败", 0x10)
        return 1
    finally:
        if acquired:
            kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)


if __name__ == "__main__":
    raise SystemExit(entry())

