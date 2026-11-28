"use strict";

/**
 * SteamNest 管理后台（需求 9）：管理员登录与付费服务功能开关。
 *
 * 管理员凭证与站点用户完全独立：Token 使用单独的 localStorage key，
 * 只用于 /admin/* 管理接口，不会覆盖站点用户的登录状态。
 * 页面由 FastAPI 同源托管；以 file:// 打开时回退到本地后端。
 */
const API_BASE = (() => {
  const override = new URLSearchParams(window.location.search).get("api");
  if (override) {
    return override.replace(/\/+$/, "");
  }
  return window.location.protocol === "file:" ? "http://127.0.0.1:8000" : "";
})();

const STORAGE_KEYS = {
  token: "steamnest.adminToken",
  username: "steamnest.adminUsername",
  expiresAt: "steamnest.adminExpiresAt",
};

const ERROR_MESSAGES = {
  "Incorrect admin username or password": "管理员用户名或密码错误。",
  "Invalid or expired admin token": "管理员登录状态已失效，请重新登录。",
};

const els = {
  loginView: document.getElementById("admin-login-view"),
  adminView: document.getElementById("admin-view"),
  loginForm: document.getElementById("admin-login-form"),
  loginBtn: document.getElementById("admin-login-btn"),
  username: document.getElementById("admin-username"),
  password: document.getElementById("admin-password"),
  adminName: document.getElementById("admin-name"),
  tokenExpiry: document.getElementById("admin-token-expiry"),
  featureList: document.getElementById("feature-list"),
  featuresStatus: document.getElementById("features-status"),
  logoutBtn: document.getElementById("admin-logout-btn"),
  message: document.getElementById("admin-message"),
};

const state = {
  token: localStorage.getItem(STORAGE_KEYS.token),
  username: localStorage.getItem(STORAGE_KEYS.username) || "",
  expiresAt: localStorage.getItem(STORAGE_KEYS.expiresAt) || "",
  features: [],
};

class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

function describeError(payload, statusCode) {
  const detail = payload && typeof payload.detail === "string" ? payload.detail : "";
  if (ERROR_MESSAGES[detail]) {
    return ERROR_MESSAGES[detail];
  }
  if (statusCode === 404 && detail.startsWith("Unknown feature:")) {
    return "未知的功能开关，请刷新页面后重试。";
  }
  return detail || `请求失败（HTTP ${statusCode}）。`;
}

async function request(path, { method = "GET", body, token = state.token } = {}) {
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
    throw new ApiError("无法连接服务器，请确认后端已经启动。", 0);
  }

  if (response.status === 204) {
    return null;
  }

  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiError(describeError(payload, response.status), response.status);
  }
  return payload;
}

function showMessage(text, type = "info") {
  els.message.textContent = text || "";
  els.message.className = `message${type === "info" ? "" : ` ${type}`}`;
}

function setButtonBusy(button, busy, busyText = "请稍候…") {
  if (!button.dataset.idleText) {
    button.dataset.idleText = button.textContent;
  }
  button.disabled = busy;
  button.textContent = busy ? busyText : button.dataset.idleText;
}

function formatDateTime(value) {
  if (!value) {
    return "—";
  }
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString("zh-CN");
}

function saveSession(token, username, expiresAt) {
  state.token = token;
  state.username = username || "";
  state.expiresAt = expiresAt || "";
  localStorage.setItem(STORAGE_KEYS.token, state.token);
  localStorage.setItem(STORAGE_KEYS.username, state.username);
  localStorage.setItem(STORAGE_KEYS.expiresAt, state.expiresAt);
}

function clearSession() {
  state.token = null;
  state.username = "";
  state.expiresAt = "";
  state.features = [];
  els.featureList.replaceChildren();
  els.loginForm.reset();
  Object.values(STORAGE_KEYS).forEach((key) => localStorage.removeItem(key));
}

function render() {
  const loggedIn = Boolean(state.token);
  els.loginView.classList.toggle("hidden", loggedIn);
  els.adminView.classList.toggle("hidden", !loggedIn);

  if (!loggedIn) {
    return;
  }

  els.adminName.textContent = state.username || "管理员";
  if (state.expiresAt) {
    const expires = new Date(state.expiresAt);
    els.tokenExpiry.textContent = Number.isNaN(expires.getTime())
      ? "管理员登录状态有效"
      : `登录有效期至 ${expires.toLocaleString("zh-CN")}`;
  } else {
    els.tokenExpiry.textContent = "管理员登录状态有效";
  }
}

function renderFeatures() {
  els.featureList.replaceChildren();

  for (const feature of state.features) {
    const item = document.createElement("li");
    item.className = "feature-item";

    const header = document.createElement("div");
    header.className = "feature-head";

    const title = document.createElement("div");
    title.className = "feature-title";
    const name = document.createElement("strong");
    name.textContent = feature.name || feature.key;
    const key = document.createElement("code");
    key.textContent = feature.key;
    title.append(name, key);

    const toggle = document.createElement("label");
    toggle.className = "checkbox-field";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = Boolean(feature.enabled);
    checkbox.setAttribute("aria-label", `${feature.name || feature.key} 开关`);
    const toggleText = document.createElement("span");
    toggleText.textContent = feature.enabled ? "已开启" : "已关闭";
    checkbox.addEventListener("change", () => {
      toggleText.textContent = checkbox.checked ? "已开启" : "已关闭";
      void onToggleFeature(feature, checkbox);
    });
    toggle.append(checkbox, toggleText);

    header.append(title, toggle);

    const description = document.createElement("small");
    description.className = "feature-description";
    description.textContent = feature.description || "";

    const meta = document.createElement("small");
    meta.className = "feature-meta";
    const operator = feature.updated_by ? `操作人：${feature.updated_by}` : "尚无操作人记录";
    meta.textContent = `最近更新：${formatDateTime(feature.updated_at)} · ${operator}`;

    item.append(header, description, meta);
    els.featureList.appendChild(item);
  }
}

function handleUnauthorized() {
  clearSession();
  render();
  showMessage("管理员登录状态已失效，请重新登录。", "error");
}

async function loadFeatures() {
  if (!state.token) {
    render();
    return;
  }

  els.featuresStatus.textContent = "正在读取功能开关…";
  try {
    const data = await request("/admin/features");
    state.features = Array.isArray(data && data.features) ? data.features : [];
    renderFeatures();
    els.featuresStatus.textContent = state.features.length ? "" : "没有可管理的功能开关。";
  } catch (error) {
    if (error.status === 401) {
      handleUnauthorized();
      return;
    }
    els.featuresStatus.textContent = error.message;
    showMessage(error.message, "error");
  }
}

async function onLogin(event) {
  event.preventDefault();
  setButtonBusy(els.loginBtn, true, "登录中…");
  showMessage("");

  try {
    const data = await request("/admin/login", {
      method: "POST",
      token: null,
      body: {
        username: els.username.value.trim(),
        password: els.password.value,
      },
    });
    saveSession(data.access_token, els.username.value.trim(), data.expires_at);
    els.password.value = "";
    render();
    await loadFeatures();
    if (state.token) {
      showMessage("管理员登录成功。", "success");
    }
  } catch (error) {
    showMessage(error.message, "error");
  } finally {
    setButtonBusy(els.loginBtn, false);
  }
}

async function onToggleFeature(feature, checkbox) {
  const desired = checkbox.checked;
  checkbox.disabled = true;
  showMessage(`正在${desired ? "开启" : "关闭"}「${feature.name || feature.key}」…`);

  try {
    const updated = await request(`/admin/features/${encodeURIComponent(feature.key)}`, {
      method: "PATCH",
      body: { enabled: desired },
    });
    const index = state.features.findIndex((item) => item.key === feature.key);
    if (index >= 0) {
      state.features[index] = { ...state.features[index], ...updated };
    }
    renderFeatures();
    showMessage(
      `「${feature.name || feature.key}」已${updated.enabled ? "开启" : "关闭"}。`,
      "success",
    );
  } catch (error) {
    // 保存失败时回滚复选框，保持页面状态与服务器一致。
    checkbox.checked = !desired;
    checkbox.disabled = false;
    if (error.status === 401) {
      handleUnauthorized();
      return;
    }
    showMessage(`保存失败：${error.message}`, "error");
    await loadFeatures();
  }
}

async function onLogout() {
  const token = state.token;
  try {
    if (token) {
      await request("/admin/logout", { method: "POST", token });
    }
  } catch {
    // 即使服务器端注销失败也清空本地 Token，避免停留在管理界面。
  }
  clearSession();
  render();
  els.featuresStatus.textContent = "正在读取功能开关…";
  showMessage("已退出管理后台。", "success");
}

function bindEvents() {
  els.loginForm.addEventListener("submit", onLogin);
  els.logoutBtn.addEventListener("click", onLogout);
}

function init() {
  bindEvents();
  render();
  if (state.token) {
    void loadFeatures();
  }
}

init();
