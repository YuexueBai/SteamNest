"use strict";

/**
 * SteamNest 账号中心：注册 / 登录 / 退出、Steam 绑定、好友与游戏赠送。
 * 页面由 FastAPI 直接托管在同源根路径，因此默认请求同源的 /auth/* 与 /steam/*。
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
  "Bind a Steam account first": "请先绑定 Steam 账号。",
  "STEAM_API_KEY is not configured": "服务器未配置 Steam Web API Key，暂时无法获取好友列表。",
  "Steam friend list is not accessible; check STEAM_API_KEY or make the profile and friend list public":
    "无法获取 Steam 好友列表：请检查 API Key，并将个人资料与好友列表设为公开。",
  "Steam inventory is not accessible; it may be private":
    "无法读取 Steam 礼物库存：请将 Steam 库存设为公开。",
  "Steam store session is not configured": "服务器未配置 Steam 商店会话，无法赠送游戏。",
  "Steam store session is not configured (STEAM_STORE_SESSION_ID / STEAM_STORE_LOGIN_SECURE)":
    "服务器未配置 Steam 商店会话，无法赠送游戏。",
  "Steam store session is invalid or expired; update STEAM_STORE_SESSION_ID / STEAM_STORE_LOGIN_SECURE":
    "Steam 商店会话已失效，请更新服务器上的商店会话配置。",
  "Steam store session does not belong to the bound Steam account":
    "服务器上的 Steam 商店会话不属于当前绑定的 Steam 账号。",
  "Recipient is not in the Steam friend list": "收礼人不在该 Steam 账号的好友列表中。",
  "Cannot send a gift to yourself": "不能给自己赠送游戏。",
  "Steam service cookie is not configured (STEAM_SERVICE_COOKIE / STEAM_SERVICE_COOKIE_FILE)":
    "服务器未配置服务账号 Cookie，无法读取服务账号好友。",
  "Steam service cookie is invalid or expired; update STEAM_SERVICE_COOKIE":
    "服务账号 Cookie 已失效，请更新服务器上的 Cookie 配置。",
  "Steam service account SteamID64 is not configured; set STEAM_SERVICE_STEAM_ID or include steamLoginSecure in the cookie":
    "无法确定服务账号的 SteamID64，请检查 Cookie 中是否包含 steamLoginSecure。",
  "Steam service account friend list is not accessible; make the profile and friend list public":
    "无法读取服务账号好友：请将服务账号的个人资料与好友列表设为公开。",
  "Steam returned an unexpected friends page; the service cookie may be invalid":
    "Steam 返回了异常的好友页面，服务账号 Cookie 可能已失效。",
  "Steam service cookie is missing sessionid; cannot send friend requests":
    "服务账号 Cookie 缺少 sessionid，无法发起好友请求。",
  "Steam says this account is already a friend": "服务账号与该 Steam 账号已是好友。",
  "Steam service account friend list is full": "服务账号好友位已满，请等待待处理请求取消后重试。",
  "Steam rate limited the friend request; try again later":
    "Steam 限制了好友请求频率，请稍后再试。",
  "No pending friend request": "当前没有待处理的好友请求。",
  "Unable to save the friend request state": "服务器保存好友请求状态失败，请稍后重试。",
  "Unable to verify the service friend list; try again later":
    "暂时无法确认服务账号好友列表，请稍后重试。",
  "Steam rejected the gift request": "Steam 拒绝了本次赠送请求，请检查礼物 ID 与好友关系。",
  "Steam did not confirm the gift was sent": "Steam 未确认赠送成功，请稍后到 Steam 库存中核对。",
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
  friendRequestSection: document.getElementById("friend-request-section"),
  friendRequestStatus: document.getElementById("friend-request-status"),
  friendRequestDetail: document.getElementById("friend-request-detail"),
  friendRequestBtn: document.getElementById("friend-request-btn"),
  friendRequestRefreshBtn: document.getElementById("friend-request-refresh-btn"),
  friendRequestCancelBtn: document.getElementById("friend-request-cancel-btn"),
  serviceFriendsSection: document.getElementById("service-friends-section"),
  serviceFriendsStatus: document.getElementById("service-friends-status"),
  serviceFriendsList: document.getElementById("service-friends-list"),
  serviceFriendsLoadBtn: document.getElementById("service-friends-load-btn"),
  friendsSection: document.getElementById("friends-section"),
  friendsStatus: document.getElementById("friends-status"),
  friendsList: document.getElementById("friends-list"),
  friendsRefreshBtn: document.getElementById("friends-refresh-btn"),
  giftsSection: document.getElementById("gifts-section"),
  giftsStatus: document.getElementById("gifts-status"),
  giftsList: document.getElementById("gifts-list"),
  giftInventoryBtn: document.getElementById("gift-inventory-btn"),
  giftForm: document.getElementById("gift-form"),
  giftId: document.getElementById("gift-id"),
  giftRecipient: document.getElementById("gift-recipient"),
  giftMessage: document.getElementById("gift-message"),
  giftOptions: document.getElementById("gift-options"),
  friendOptions: document.getElementById("friend-options"),
  logoutBtn: document.getElementById("logout-btn"),
  message: document.getElementById("message"),
};

const PERSONA_STATES = {
  0: "离线",
  1: "在线",
  2: "忙碌",
  3: "离开",
  4: "打盹",
  5: "想交易",
  6: "想玩游戏",
};

const GIFT_STATUS_LABELS = {
  pending: "处理中",
  sent: "已赠送",
  failed: "赠送失败",
};

const FRIEND_REQUEST_STATUS_LABELS = {
  pending: "等待对方处理",
  accepted: "已是好友",
  cancelled: "已取消",
  failed: "发送失败",
};

const state = {
  token: localStorage.getItem(STORAGE_KEYS.token),
  username: localStorage.getItem(STORAGE_KEYS.username) || "",
  expiresAt: localStorage.getItem(STORAGE_KEYS.expiresAt) || "",
  steamAccount: null,
  steamLoaded: false,
  friendRequest: null,
  friendRequestLoaded: false,
  serviceFriends: [],
  serviceFriendsLoaded: false,
  serviceFriendsMeta: null,
  friends: [],
  friendsLoaded: false,
  friendsSource: "cache",
  friendsSyncedAt: null,
  gifts: [],
  giftsLoaded: false,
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
  if (field === "steam_id" || field === "recipient_steam_id") {
    return "请输入 SteamID64 或个人资料链接。";
  }
  if (field === "gift_id") {
    return "礼物 ID 应为纯数字（可从礼物库存或 sendgift 链接中获取）。";
  }
  if (field === "message") {
    return "礼物留言最多 512 个字符。";
  }
  if (field === "signature") {
    return "礼物签名最多 128 个字符。";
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
  // 服务账号好友与当前账号是否绑定 Steam 无关，登录后即可读取。
  els.serviceFriendsSection.classList.toggle("hidden", !loggedIn);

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
    els.friendRequestSection.classList.add("hidden");
    els.friendsSection.classList.add("hidden");
    els.giftsSection.classList.add("hidden");
    return;
  }

  const account = state.steamAccount;
  els.steamStatus.textContent = account ? "已绑定" : "未绑定";
  els.steamForm.classList.toggle("hidden", Boolean(account));
  els.steamBound.classList.toggle("hidden", !account);
  els.friendRequestSection.classList.toggle("hidden", !account);
  els.friendsSection.classList.toggle("hidden", !account);
  els.giftsSection.classList.toggle("hidden", !account);

  if (!account) {
    return;
  }

  renderFriendRequest();

  els.steamIdValue.textContent = account.steam_id;
  const boundAt = account.bound_at ? new Date(account.bound_at) : null;
  els.steamBoundAt.textContent = boundAt && !Number.isNaN(boundAt.getTime())
    ? `绑定时间：${boundAt.toLocaleString("zh-CN")}`
    : "";

  renderFriends();
  renderGifts();
}

function renderFriendRequest() {
  els.friendRequestBtn.classList.remove("hidden");
  els.friendRequestRefreshBtn.classList.add("hidden");
  els.friendRequestCancelBtn.classList.add("hidden");
  els.friendRequestBtn.disabled = false;

  if (!state.friendRequestLoaded) {
    els.friendRequestStatus.textContent = "正在读取好友请求状态…";
    els.friendRequestDetail.textContent = "";
    els.friendRequestBtn.classList.add("hidden");
    return;
  }

  const request = state.friendRequest;
  if (!request) {
    els.friendRequestStatus.textContent = "尚未发起好友请求。";
    els.friendRequestDetail.textContent =
      "服务账号会主动向当前绑定的 Steam 账号发起好友请求，绑定后会自动尝试；请求超过 5 分钟未处理将自动取消。";
    els.friendRequestBtn.textContent = "发起好友请求";
    return;
  }

  els.friendRequestStatus.textContent =
    `状态：${FRIEND_REQUEST_STATUS_LABELS[request.status] || request.status}`;

  const expiresAt = request.expires_at ? new Date(request.expires_at) : null;
  if (request.status === "pending") {
    els.friendRequestDetail.textContent = expiresAt && !Number.isNaN(expiresAt.getTime())
      ? `等待对方在 ${expiresAt.toLocaleTimeString("zh-CN")} 前处理；超时后服务账号会自动取消请求并释放好友位。`
      : "等待对方处理；5 分钟内未处理会自动取消请求并释放好友位。";
    els.friendRequestBtn.classList.add("hidden");
    els.friendRequestRefreshBtn.classList.remove("hidden");
    els.friendRequestCancelBtn.classList.remove("hidden");
    return;
  }

  if (request.status === "accepted") {
    els.friendRequestDetail.textContent = "服务账号与该 Steam 账号已是好友。";
    els.friendRequestBtn.classList.add("hidden");
    return;
  }

  if (request.status === "failed") {
    els.friendRequestDetail.textContent =
      `发送失败：${ERROR_MESSAGES[request.error] || request.error || "未知原因"}`;
    els.friendRequestBtn.textContent = "重新发起好友请求";
    return;
  }

  els.friendRequestDetail.textContent =
    "请求已取消（5 分钟内未处理或手动取消），服务账号好友位已释放，可重新发起。";
  els.friendRequestBtn.textContent = "重新发起好友请求";
}

function describePersonaState(friend) {
  if (friend.game_name) {
    return `正在玩 ${friend.game_name}`;
  }
  return PERSONA_STATES[friend.persona_state] || "状态未知";
}

function renderFriends() {
  els.friendsList.replaceChildren();
  els.friendOptions.replaceChildren();

  if (!state.friendsLoaded) {
    els.friendsStatus.textContent = "尚未同步好友列表，点击下方按钮从 Steam 获取。";
    return;
  }

  const syncedAt = state.friendsSyncedAt ? new Date(state.friendsSyncedAt) : null;
  const syncedText = syncedAt && !Number.isNaN(syncedAt.getTime())
    ? `上次同步：${syncedAt.toLocaleString("zh-CN")}`
    : "";

  if (!state.friends.length) {
    els.friendsStatus.textContent = state.friendsSyncedAt
      ? `暂无好友。${syncedText}`
      : "尚未同步好友列表，点击下方按钮从 Steam 获取。";
    return;
  }

  const sourceText = state.friendsSource === "cache" ? "缓存" : "Steam";
  els.friendsStatus.textContent =
    `${state.friends.length} 位好友（${sourceText}）${syncedText ? ` · ${syncedText}` : ""}`;

  for (const friend of state.friends) {
    const item = document.createElement("li");
    item.className = "friend-item";

    const onlineDot = document.createElement("span");
    onlineDot.className = "online-dot";
    if (friend.persona_state) {
      onlineDot.classList.add("online");
    }
    onlineDot.setAttribute("aria-hidden", "true");

    const avatar = document.createElement("span");
    avatar.className = "friend-avatar";
    if (friend.avatar_url) {
      const image = document.createElement("img");
      image.src = friend.avatar_url.replace(/^http:/, "https:");
      image.alt = "";
      image.loading = "lazy";
      avatar.appendChild(image);
    } else {
      avatar.textContent = (friend.personaname || friend.steam_id).slice(0, 1).toUpperCase();
    }

    const meta = document.createElement("div");
    meta.className = "friend-meta";
    const name = document.createElement("strong");
    name.textContent = friend.personaname || friend.steam_id;
    const detail = document.createElement("small");
    detail.textContent = describePersonaState(friend);
    meta.append(name, detail);

    item.append(onlineDot, avatar, meta);
    if (friend.profile_url) {
      item.title = friend.profile_url;
    }
    els.friendsList.appendChild(item);

    const option = document.createElement("option");
    option.value = friend.steam_id;
    option.label = friend.personaname || friend.steam_id;
    els.friendOptions.appendChild(option);
  }
}

function renderServiceFriends() {
  els.serviceFriendsList.replaceChildren();

  if (!state.serviceFriendsLoaded) {
    els.serviceFriendsStatus.textContent = "读取服务账号好友长期缓存，并匹配已绑定的站点账号。";
    return;
  }

  const meta = state.serviceFriendsMeta || {};
  const syncedAt = meta.syncedAt ? new Date(meta.syncedAt) : null;
  const syncedText = syncedAt && !Number.isNaN(syncedAt.getTime())
    ? ` · 同步时间：${syncedAt.toLocaleString("zh-CN")}`
    : "";
  const accountText = meta.serviceSteamId ? `服务账号 ${meta.serviceSteamId} · ` : "";
  const sourceText = meta.source === "steam" ? "实时" : "缓存";

  if (!state.serviceFriends.length) {
    els.serviceFriendsStatus.textContent =
      `服务账号暂无好友（${sourceText}）。${accountText ? `${accountText}${syncedText}` : syncedText}`;
    return;
  }

  els.serviceFriendsStatus.textContent =
    `${accountText}${meta.friendCount} 位好友（${sourceText}） · 已匹配 ${meta.matchedCount} 个站点账号${syncedText}`;

  for (const friend of state.serviceFriends) {
    const item = document.createElement("li");
    item.className = "friend-item";
    if (friend.user_id !== null && friend.user_id !== undefined) {
      item.classList.add("matched");
    }

    const avatar = document.createElement("span");
    avatar.className = "friend-avatar";
    if (friend.avatar_url) {
      const image = document.createElement("img");
      image.src = friend.avatar_url.replace(/^http:/, "https:");
      image.alt = "";
      image.loading = "lazy";
      avatar.appendChild(image);
    } else {
      avatar.textContent = (friend.personaname || friend.steam_id).slice(0, 1).toUpperCase();
    }

    const friendMeta = document.createElement("div");
    friendMeta.className = "friend-meta";
    const name = document.createElement("strong");
    name.textContent = friend.personaname || friend.steam_id;
    const detail = document.createElement("small");
    detail.textContent = friend.username
      ? `已绑定站点账号：${friend.username}`
      : `SteamID64：${friend.steam_id}`;
    friendMeta.append(name, detail);

    item.append(avatar, friendMeta);

    if (friend.username) {
      const badge = document.createElement("span");
      badge.className = "friend-badge";
      badge.textContent = "已匹配";
      item.appendChild(badge);
    }

    if (friend.profile_url) {
      item.title = friend.profile_url;
    }
    els.serviceFriendsList.appendChild(item);
  }
}

function renderGifts() {
  els.giftsList.replaceChildren();

  if (!state.giftsLoaded) {
    els.giftsStatus.textContent = "尚未加载赠送记录。";
    return;
  }

  if (!state.gifts.length) {
    els.giftsStatus.textContent = "暂无赠送记录。";
    return;
  }

  els.giftsStatus.textContent = `共 ${state.gifts.length} 条赠送记录`;

  for (const gift of state.gifts) {
    const item = document.createElement("li");
    item.className = "gift-item";

    const header = document.createElement("header");
    const title = document.createElement("strong");
    title.textContent = gift.recipient_name || gift.recipient_steam_id;
    const statusPill = document.createElement("span");
    statusPill.className = `status-pill ${gift.status}`;
    statusPill.textContent = GIFT_STATUS_LABELS[gift.status] || gift.status;
    header.append(title, statusPill);

    const detail = document.createElement("small");
    const createdAt = gift.created_at ? new Date(gift.created_at) : null;
    const createdText = createdAt && !Number.isNaN(createdAt.getTime())
      ? createdAt.toLocaleString("zh-CN")
      : "时间未知";
    detail.textContent = `礼物 ID：${gift.gift_id} · ${createdText}`;

    item.append(header, detail);

    if (gift.message) {
      const message = document.createElement("small");
      message.textContent = `留言：${gift.message}`;
      item.appendChild(message);
    }

    if (gift.error) {
      const error = document.createElement("small");
      error.className = "gift-error";
      error.textContent = ERROR_MESSAGES[gift.error] || gift.error;
      item.appendChild(error);
    }

    els.giftsList.appendChild(item);
  }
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
  state.friendRequest = null;
  state.friendRequestLoaded = false;
  state.serviceFriends = [];
  state.serviceFriendsLoaded = false;
  state.serviceFriendsMeta = null;
  state.friends = [];
  state.friendsLoaded = false;
  state.friendsSource = "cache";
  state.friendsSyncedAt = null;
  state.gifts = [];
  state.giftsLoaded = false;
  els.steamInput.value = "";
  els.serviceFriendsList.replaceChildren();
  els.friendsList.replaceChildren();
  els.friendOptions.replaceChildren();
  els.giftOptions.replaceChildren();
  els.giftsList.replaceChildren();
  els.giftForm.reset();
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
    if (!state.steamAccount) {
      state.friendRequest = null;
      state.friendRequestLoaded = false;
    }
    renderSteam();

    if (state.steamAccount) {
      // 页面加载时只读本地缓存，避免无谓地调用 Steam 接口；用户可手动刷新。
      await Promise.all([
        loadFriends({ refresh: false, silent: true }),
        loadGifts({ silent: true }),
        loadFriendRequest({ silent: true }),
      ]);
    }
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

async function loadFriends({ refresh = false, silent = false } = {}) {
  if (!state.token || !state.steamAccount) {
    return;
  }

  setButtonBusy(els.friendsRefreshBtn, true, "加载中…");
  if (!state.friendsLoaded) {
    els.friendsStatus.textContent = "正在获取好友列表…";
  }

  try {
    const data = await request(`/steam/friends?refresh=${refresh ? "true" : "false"}`, {
      token: state.token,
    });
    state.friends = Array.isArray(data.friends) ? data.friends : [];
    state.friendsLoaded = true;
    state.friendsSource = data.source || "cache";
    state.friendsSyncedAt = data.synced_at || null;
    renderFriends();

    if (!silent) {
      showMessage(
        refresh
          ? `已同步 ${state.friends.length} 位 Steam 好友。`
          : `已加载 ${state.friends.length} 位好友缓存。`,
        "success",
      );
    }
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    els.friendsStatus.textContent = error.message;
    if (!silent) {
      showMessage(error.message, "error");
    }
  } finally {
    setButtonBusy(els.friendsRefreshBtn, false);
  }
}

async function loadServiceFriends() {
  if (!state.token) {
    return;
  }

  clearMessage();
  setButtonBusy(els.serviceFriendsLoadBtn, true, "读取中…");
  els.serviceFriendsStatus.textContent = "正在使用服务账号 Cookie 读取好友…";

  try {
    // 手动读取时强制回源，顺带刷新服务端的长期好友缓存。
    const data = await request("/steam/service/friends?refresh=true", { token: state.token });
    state.serviceFriends = Array.isArray(data.friends) ? data.friends : [];
    state.serviceFriendsLoaded = true;
    state.serviceFriendsMeta = {
      serviceSteamId: data.service_steam_id || null,
      friendCount: data.friend_count ?? state.serviceFriends.length,
      matchedCount: data.matched_count ?? 0,
      syncedAt: data.synced_at || null,
      source: data.source || "cache",
    };
    renderServiceFriends();
    showMessage(
      `服务账号好友 ${state.serviceFriendsMeta.friendCount} 位，匹配到 ${state.serviceFriendsMeta.matchedCount} 个站点账号。`,
      "success",
    );
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    state.serviceFriendsLoaded = false;
    els.serviceFriendsStatus.textContent = error.message;
    showMessage(error.message, "error");
  } finally {
    setButtonBusy(els.serviceFriendsLoadBtn, false);
  }
}

async function loadFriendRequest({ silent = false } = {}) {
  if (!state.token || !state.steamAccount) {
    state.friendRequest = null;
    state.friendRequestLoaded = false;
    renderFriendRequest();
    return;
  }

  try {
    const data = await request("/steam/friend-requests", { token: state.token });
    state.friendRequest = data || null;
    state.friendRequestLoaded = true;
    renderFriendRequest();
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    state.friendRequestLoaded = true;
    els.friendRequestStatus.textContent = error.message;
    els.friendRequestDetail.textContent = "";
    els.friendRequestBtn.classList.add("hidden");
    if (!silent) {
      showMessage(error.message, "error");
    }
  }
}

async function onRequestFriend() {
  if (!state.steamAccount) {
    showMessage("请先绑定 Steam 账号。", "error");
    return;
  }

  clearMessage();
  els.friendRequestBtn.disabled = true;
  els.friendRequestBtn.textContent = "发送中…";

  try {
    const requestData = await request("/steam/friend-requests", {
      method: "POST",
      token: state.token,
    });
    state.friendRequest = requestData;
    state.friendRequestLoaded = true;
    renderFriendRequest();
    if (requestData.status === "accepted") {
      showMessage("服务账号与该 Steam 账号已是好友。", "success");
    } else {
      showMessage("好友请求已发送，5 分钟内未处理会自动取消。", "success");
    }
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    showMessage(error.message, "error");
    await loadFriendRequest({ silent: true });
  } finally {
    els.friendRequestBtn.disabled = false;
    renderFriendRequest();
  }
}

async function onRefreshFriendRequest() {
  els.friendRequestRefreshBtn.disabled = true;
  els.friendRequestRefreshBtn.textContent = "刷新中…";
  try {
    await loadFriendRequest();
    showMessage("好友请求状态已刷新。", "success");
  } finally {
    els.friendRequestRefreshBtn.disabled = false;
    els.friendRequestRefreshBtn.textContent = "刷新状态";
  }
}

async function onCancelFriendRequest() {
  clearMessage();
  els.friendRequestCancelBtn.disabled = true;
  els.friendRequestCancelBtn.textContent = "取消中…";

  try {
    await request("/steam/friend-requests", { method: "DELETE", token: state.token });
    showMessage("已取消好友请求。", "success");
    await loadFriendRequest({ silent: true });
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    showMessage(error.message, "error");
    await loadFriendRequest({ silent: true });
  } finally {
    els.friendRequestCancelBtn.disabled = false;
    els.friendRequestCancelBtn.textContent = "取消请求";
  }
}

async function loadGifts({ silent = false } = {}) {
  if (!state.token) {
    return;
  }

  try {
    const gifts = await request("/steam/gifts", { token: state.token });
    state.gifts = Array.isArray(gifts) ? gifts : [];
    state.giftsLoaded = true;
    renderGifts();
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    els.giftsStatus.textContent = error.message;
    if (!silent) {
      showMessage(error.message, "error");
    }
  }
}

async function loadGiftInventory() {
  if (!state.steamAccount) {
    showMessage("请先绑定 Steam 账号。", "error");
    return;
  }

  clearMessage();
  setButtonBusy(els.giftInventoryBtn, true, "加载中…");
  try {
    const data = await request("/steam/gifts/inventory", { token: state.token });
    const gifts = Array.isArray(data.gifts) ? data.gifts : [];
    els.giftOptions.replaceChildren();

    for (const gift of gifts) {
      const option = document.createElement("option");
      option.value = gift.gift_id;
      option.label = gift.game_name
        ? `${gift.game_name}（${gift.gift_id}）`
        : `礼物 ${gift.gift_id}`;
      els.giftOptions.appendChild(option);
    }

    els.giftsStatus.textContent = gifts.length
      ? `库存中有 ${gifts.length} 个可赠送礼物，已加入礼物 ID 候选。`
      : "库存中没有可赠送的礼物副本。";
    showMessage(
      gifts.length ? `已加载 ${gifts.length} 个礼物。` : "库存中没有可赠送的礼物副本。",
      gifts.length ? "success" : "info",
    );
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    els.giftsStatus.textContent = error.message;
    showMessage(error.message, "error");
  } finally {
    setButtonBusy(els.giftInventoryBtn, false);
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
    state.friendRequest = null;
    state.friendRequestLoaded = false;
    els.steamInput.value = "";
    renderSteam();
    showMessage("Steam 账号绑定成功。", "success");
    // 好友同步可能较慢，不阻塞绑定按钮恢复。
    void loadFriends({ refresh: true, silent: true });
    void loadGifts({ silent: true });
    // 服务端的自动好友请求在响应后异步执行，稍后再读一次状态。
    void loadFriendRequest({ silent: true });
    setTimeout(() => {
      if (state.steamAccount) {
        void loadFriendRequest({ silent: true });
      }
    }, 2000);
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
    state.friendRequest = null;
    state.friendRequestLoaded = false;
    state.friends = [];
    state.friendsLoaded = false;
    state.friendsSyncedAt = null;
    state.gifts = [];
    state.giftsLoaded = false;
    els.friendOptions.replaceChildren();
    els.giftOptions.replaceChildren();
    els.giftForm.reset();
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

async function onSendGift(event) {
  event.preventDefault();
  clearMessage();

  if (!state.steamAccount) {
    showMessage("请先绑定 Steam 账号。", "error");
    return;
  }

  const giftId = els.giftId.value.trim();
  const recipientSteamId = els.giftRecipient.value.trim();
  const message = els.giftMessage.value.trim();
  if (!giftId || !recipientSteamId) {
    showMessage("请填写礼物 ID 和收礼好友。", "error");
    return;
  }

  setFormBusy(els.giftForm, true, "赠送中…");
  try {
    const gift = await request("/steam/gifts", {
      method: "POST",
      token: state.token,
      body: {
        gift_id: giftId,
        recipient_steam_id: recipientSteamId,
        message,
      },
    });
    state.gifts.unshift(gift);
    state.giftsLoaded = true;
    els.giftForm.reset();
    renderGifts();
    showMessage("游戏赠送成功。", "success");
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    showMessage(error.message, "error");
    // 后端即使失败也会留下赠送记录，重新加载以便核对失败原因。
    await loadGifts({ silent: true });
  } finally {
    setFormBusy(els.giftForm, false);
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
  els.friendRequestBtn.addEventListener("click", onRequestFriend);
  els.friendRequestRefreshBtn.addEventListener("click", onRefreshFriendRequest);
  els.friendRequestCancelBtn.addEventListener("click", onCancelFriendRequest);
  els.serviceFriendsLoadBtn.addEventListener("click", loadServiceFriends);
  els.friendsRefreshBtn.addEventListener("click", () => loadFriends({ refresh: true }));
  els.giftInventoryBtn.addEventListener("click", loadGiftInventory);
  els.giftForm.addEventListener("submit", onSendGift);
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
