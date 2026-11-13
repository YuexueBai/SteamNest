"use strict";

/**
 * SteamNest 账号注册 / 登录 / 退出验收页。
 * 页面由 FastAPI 直接托管在同源根路径，因此默认请求同源的 /auth/*。
 * 如果直接以 file:// 打开，则回退到本地后端 http://127.0.0.1:8000；
 * 也可以用 ?api=http://host:port 手动指定后端地址。
 */
const API_BASE = (() => {
  const override = new URLSearchParams(window.location.search).get("api");
  if (override) {
    return override.replace(/\/+$/, "");
  }
  return window.location.protocol === "file:" ? "http://127.0.0.1:8000" : "";
})();

const STORAGE_KEYS = {
  token: "steamnest.token",
  username: "steamnest.username",
  expiresAt: "steamnest.expiresAt",
};

const ERROR_MESSAGES = {
  "Username already exists": "用户名已存在，请更换一个。",
  "Incorrect username or password": "用户名或密码错误。",
  "Invalid or expired authentication token": "登录状态已失效，请重新登录。",
  "Invalid SteamID64": "SteamID64 无效：请输入 17 位 SteamID64、/profiles/ 个人资料链接或 STEAM_0 格式。",
  "This account already has a bound Steam account": "当前账号已绑定 Steam 账号，请先解绑。",
  "This Steam account is already bound to another account": "该 Steam 账号已被其他账号绑定。",
  "Steam account binding conflict": "绑定发生冲突，请刷新页面后重试。",
};

const els = {
  tabs: document.querySelectorAll(".tab"),
  guestView: document.getElementById("guest-view"),
  userView: document.getElementById("user-view"),
  loginForm: document.getElementById("login-form"),
  registerForm: document.getElementById("register-form"),
  loginUsername: document.getElementById("login-username"),
  loginPassword: document.getElementById("login-password"),
  registerUsername: document.getElementById("register-username"),
  registerPassword: document.getElementById("register-password"),
  registerConfirm: document.getElementById("register-confirm"),
  userName: document.getElementById("user-name"),
  userAvatar: document.getElementById("user-avatar"),
  tokenExpiry: document.getElementById("token-expiry"),
  steamStatus: document.getElementById("steam-status"),
  steamForm: document.getElementById("steam-form"),
  steamBound: document.getElementById("steam-bound"),
  steamInput: document.getElementById("steam-input"),
  steamIdValue: document.getElementById("steam-id-value"),
  steamBoundAt: document.getElementById("steam-bound-at"),
  steamUnbindBtn: document.getElementById("steam-unbind-btn"),
  logoutBtn: document.getElementById("logout-btn"),
  message: document.getElementById("message"),
};

const state = {
  token: localStorage.getItem(STORAGE_KEYS.token),
  username: localStorage.getItem(STORAGE_KEYS.username) || "",
  expiresAt: localStorage.getItem(STORAGE_KEYS.expiresAt) || "",
  steamAccount: null,
  steamLoaded: false,
};

class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

function describeValidationItem(item) {
  const field = Array.isArray(item.loc) ? item.loc[item.loc.length - 1] : "";
  if (field === "username") {
    return "用户名需为 3-32 位字母、数字、下划线、点或短横线。";
  }
  if (field === "password") {
    return "密码长度需为 8-128 位。";
  }
  if (field === "steam_id") {
    return "请输入 SteamID64 或个人资料链接。";
  }
  return item.msg || "参数不合法。";
}

function describeError(payload, status) {
  const detail = payload && payload.detail;

  if (typeof detail === "string") {
    return ERROR_MESSAGES[detail] || detail;
  }

  if (Array.isArray(detail) && detail.length > 0) {
    return [...new Set(detail.map(describeValidationItem))].join(" ");
  }

  return `请求失败（HTTP ${status}）。`;
}

async function request(path, { method = "GET", body, token } = {}) {
  const headers = { Accept: "application/json" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  let response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError("无法连接到服务器，请确认后端服务已启动。", 0);
  }

  if (response.status === 204) {
    return null;
  }

  const contentType = response.headers.get("content-type") || "";
  const payload = contentType.includes("application/json")
    ? await response.json().catch(() => null)
    : null;

  if (!response.ok) {
    throw new ApiError(describeError(payload, response.status), response.status);
  }

  return payload;
}

function showMessage(text, type = "info") {
  els.message.textContent = text;
  els.message.className = `message ${type}`;
}

function clearMessage() {
  els.message.textContent = "";
  els.message.className = "message";
}

function setActiveTab(tabName) {
  els.tabs.forEach((tab) => {
    const active = tab.dataset.tab === tabName;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", String(active));
  });
  els.loginForm.classList.toggle("hidden", tabName !== "login");
  els.registerForm.classList.toggle("hidden", tabName !== "register");
  clearMessage();
}

function setFormBusy(form, busy, busyText = "请稍候…") {
  const button = form.querySelector('button[type="submit"]');
  if (!button) {
    return;
  }
  if (!button.dataset.idleText) {
    button.dataset.idleText = button.textContent;
  }
  button.disabled = busy;
  button.textContent = busy ? busyText : button.dataset.idleText;
}

function setButtonBusy(button, busy, busyText = "请稍候…") {
  if (!button.dataset.idleText) {
    button.dataset.idleText = button.textContent;
  }
  button.disabled = busy;
  button.textContent = busy ? busyText : button.dataset.idleText;
}

function render() {
  const loggedIn = Boolean(state.token);
  els.guestView.classList.toggle("hidden", loggedIn);
  els.userView.classList.toggle("hidden", !loggedIn);

  if (!loggedIn) {
    return;
  }

  const name = state.username || "已登录用户";
  els.userName.textContent = name;
  els.userAvatar.textContent = name.slice(0, 1).toUpperCase();

  if (state.expiresAt) {
    const expires = new Date(state.expiresAt);
    els.tokenExpiry.textContent = Number.isNaN(expires.getTime())
      ? "登录状态有效"
      : `登录有效期至 ${expires.toLocaleString("zh-CN")}`;
  } else {
    els.tokenExpiry.textContent = "登录状态有效";
  }

  renderSteam();
}

function renderSteam() {
  if (!state.steamLoaded) {
    els.steamStatus.textContent = "正在检查绑定状态…";
    els.steamForm.classList.add("hidden");
    els.steamBound.classList.add("hidden");
    return;
  }

  const account = state.steamAccount;
  els.steamStatus.textContent = account ? "已绑定" : "未绑定";
  els.steamForm.classList.toggle("hidden", Boolean(account));
  els.steamBound.classList.toggle("hidden", !account);

  if (!account) {
    return;
  }

  els.steamIdValue.textContent = account.steam_id;
  const boundAt = account.bound_at ? new Date(account.bound_at) : null;
  els.steamBoundAt.textContent = boundAt && !Number.isNaN(boundAt.getTime())
    ? `绑定时间：${boundAt.toLocaleString("zh-CN")}`
    : "";
}

function saveSession(token, username, expiresAt) {
  state.token = token;
  state.username = username;
  state.expiresAt = expiresAt || "";

  localStorage.setItem(STORAGE_KEYS.token, state.token);
  localStorage.setItem(STORAGE_KEYS.username, state.username);
  if (state.expiresAt) {
    localStorage.setItem(STORAGE_KEYS.expiresAt, state.expiresAt);
  } else {
    localStorage.removeItem(STORAGE_KEYS.expiresAt);
  }
}

function clearSession() {
  state.token = null;
  state.username = "";
  state.expiresAt = "";
  state.steamAccount = null;
  state.steamLoaded = false;
  els.steamInput.value = "";
  Object.values(STORAGE_KEYS).forEach((key) => localStorage.removeItem(key));
}

async function loadSteamBinding() {
  if (!state.token) {
    state.steamAccount = null;
    state.steamLoaded = false;
    renderSteam();
    return;
  }

  try {
    const data = await request("/steam/binding", { token: state.token });
    state.steamAccount = data.bound ? data.steam_account : null;
    state.steamLoaded = true;
    renderSteam();
  } catch (error) {
    state.steamLoaded = false;
    renderSteam();
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
    } else {
      els.steamStatus.textContent = "绑定状态获取失败";
      showMessage(error.message, "error");
    }
  }
}

async function loadCurrentUser({ silent = false } = {}) {
  if (!state.token) {
    return false;
  }

  try {
    const user = await request("/auth/me", { token: state.token });
    state.username = user.username;
    localStorage.setItem(STORAGE_KEYS.username, user.username);
    render();
    await loadSteamBinding();
    return true;
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
    } else if (!silent) {
      showMessage(error.message, "error");
    }
    return false;
  }
}

async function onLogin(event) {
  event.preventDefault();
  clearMessage();

  const username = els.loginUsername.value.trim();
  const password = els.loginPassword.value;
  if (!username || !password) {
    showMessage("请输入用户名和密码。", "error");
    return;
  }

  setFormBusy(els.loginForm, true);
  try {
    const data = await request("/auth/login", {
      method: "POST",
      body: { username, password },
    });
    saveSession(data.access_token, username, data.expires_at);
    els.loginForm.reset();
    render();
    showMessage("登录成功，欢迎回来！", "success");
    await loadCurrentUser({ silent: true });
  } catch (error) {
    showMessage(error.message, "error");
  } finally {
    setFormBusy(els.loginForm, false);
  }
}

async function onRegister(event) {
  event.preventDefault();
  clearMessage();

  const username = els.registerUsername.value.trim();
  const password = els.registerPassword.value;
  const confirm = els.registerConfirm.value;

  if (!username || !password) {
    showMessage("请输入用户名和密码。", "error");
    return;
  }
  if (password !== confirm) {
    showMessage("两次输入的密码不一致。", "error");
    return;
  }

  setFormBusy(els.registerForm, true);
  try {
    await request("/auth/register", {
      method: "POST",
      body: { username, password },
    });
    els.registerForm.reset();
    els.loginUsername.value = username;
    setActiveTab("login");
    els.loginPassword.focus();
    showMessage(`账号「${username}」注册成功，请登录。`, "success");
  } catch (error) {
    showMessage(error.message, "error");
  } finally {
    setFormBusy(els.registerForm, false);
  }
}

async function onLogout() {
  if (!state.token) {
    clearSession();
    render();
    return;
  }

  els.logoutBtn.disabled = true;
  let requestError = null;

  try {
    await request("/auth/logout", { method: "POST", token: state.token });
  } catch (error) {
    requestError = error;
  } finally {
    clearSession();
    els.logoutBtn.disabled = false;
    render();

    if (requestError && requestError.status === 0) {
      showMessage("已退出本地登录，但无法连接服务器。", "error");
    } else if (requestError && requestError.status !== 401) {
      showMessage(`已退出本地登录，但服务器返回：${requestError.message}`, "error");
    } else {
      showMessage("已退出登录。", "success");
    }
  }
}

async function onBindSteam(event) {
  event.preventDefault();
  clearMessage();

  const steamId = els.steamInput.value.trim();
  if (!steamId) {
    showMessage("请输入 SteamID64 或个人资料链接。", "error");
    return;
  }

  setFormBusy(els.steamForm, true, "绑定中…");
  try {
    const account = await request("/steam/binding", {
      method: "POST",
      token: state.token,
      body: { steam_id: steamId },
    });
    state.steamAccount = account;
    state.steamLoaded = true;
    els.steamInput.value = "";
    renderSteam();
    showMessage("Steam 账号绑定成功。", "success");
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
    } else {
      showMessage(error.message, "error");
    }
  } finally {
    setFormBusy(els.steamForm, false);
  }
}

async function onUnbindSteam() {
  clearMessage();
  setButtonBusy(els.steamUnbindBtn, true, "解绑中…");
  try {
    await request("/steam/binding", { method: "DELETE", token: state.token });
    state.steamAccount = null;
    state.steamLoaded = true;
    renderSteam();
    showMessage("已解绑 Steam 账号。", "success");
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
    } else {
      showMessage(error.message, "error");
    }
  } finally {
    setButtonBusy(els.steamUnbindBtn, false);
  }
}

function bindEvents() {
  els.tabs.forEach((tab) => {
    tab.addEventListener("click", () => setActiveTab(tab.dataset.tab));
  });
  els.loginForm.addEventListener("submit", onLogin);
  els.registerForm.addEventListener("submit", onRegister);
  els.steamForm.addEventListener("submit", onBindSteam);
  els.steamUnbindBtn.addEventListener("click", onUnbindSteam);
  els.logoutBtn.addEventListener("click", onLogout);
}

async function init() {
  bindEvents();
  render();

  if (state.token) {
    await loadCurrentUser();
  } else {
    setActiveTab("login");
  }
}

init();
