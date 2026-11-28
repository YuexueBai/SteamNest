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
  "Feature is disabled: game_shop": "游戏出售服务暂未开放。",
  "Invalid SteamID64": "SteamID64 无效：请输入 17 位 SteamID64、/profiles/ 个人资料链接或 STEAM_0 格式。",
  "This account already has a bound Steam account": "当前账号已绑定 Steam 账号，请先解绑。",
  "This Steam account is already bound to another account": "该 Steam 账号已被其他账号绑定。",
  "Steam account binding conflict": "绑定发生冲突，请刷新页面后重试。",
  "Steam Web API is not configured; cannot verify the Steam account":
    "服务器未配置 Steam Web API Key，暂时无法校验该 Steam 账号。",
  "Steam Web API rejected the account lookup; check STEAM_API_KEY":
    "Steam 拒绝了账号查询，请检查服务器上的 STEAM_API_KEY 是否有效。",
  "Unable to verify the Steam account with Steam right now; try again later":
    "暂时无法向 Steam 校验该账号，请稍后重试。",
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
  "The service account has not added this Steam account as a friend":
    "服务账号尚未添加当前 Steam 账号为好友，请先通过好友请求建立好友关系。",
  "No gift copy of this game is available in the service account inventory":
    "服务账号库存中没有该游戏的礼物副本，暂时无法下单。",
  "The game is free or has no purchasable price in the configured store region":
    "该游戏免费或当前商店地区不可购买，无法下单。",
  "Only Steam games can be purchased with this flow": "该条目不是可购买的游戏，无法下单。",
  "Steam game details are not available for this app":
    "Steam 未返回该游戏的信息，可能已下架或当前地区不可用。",
  "Steam service store session is not configured (STEAM_SERVICE_STORE_SESSION_ID / STEAM_SERVICE_STORE_LOGIN_SECURE or STEAM_SERVICE_COOKIE)":
    "服务器未配置服务账号的 Steam 商店会话，无法由服务账号赠送游戏。",
  "Steam service store session is invalid or expired; update STEAM_SERVICE_STORE_SESSION_ID / STEAM_SERVICE_STORE_LOGIN_SECURE or STEAM_SERVICE_COOKIE":
    "服务账号的 Steam 商店会话已失效，请更新服务器上的服务账号商店会话配置。",
  "Steam service store session does not belong to the service account":
    "服务器上的 Steam 商店会话不属于服务账号。",
  "Order not found": "订单不存在。",
  "Order is not awaiting payment": "订单当前状态不可支付或取消。",
  "Order has expired": "订单已超时，锁定的礼物已释放，请重新下单。",
  "Order is not ready for gifting": "订单尚未支付，无法赠送。",
  "Order is not in a deliverable state": "订单当前状态不可重试赠送。",
  "The bound Steam account changed; the gift cannot be delivered":
    "绑定账号已变更，无法继续赠送该订单，请联系管理员处理。",
  "Unable to confirm when the service account became friends with this Steam account":
    "无法确认服务账号与当前 Steam 账号成为好友的时间，暂时无法赠送。",
  "Steam requires a longer friendship before this gift can be sent":
    "Steam 判定好友时长不足，暂时无法赠送；已支付订单会保留，可等待满足条件后重试或退款。",
  "Payment must be confirmed by the payment provider":
    "当前为外部支付模式，请通过支付系统完成付款确认。",
  "Payment callback is not configured": "服务器未配置支付回调。",
  "Invalid payment callback secret": "支付回调密钥无效。",
  "Steam award provider accounts are not configured":
    "服务器未配置社区奖励服务账号（STEAM_AWARD_ACCOUNT_CONFIG / STEAM_AWARD_PROVIDER_STEAM_IDS）。",
  "Steam profile must be public to receive community awards":
    "收礼的 Steam 资料必须设为公开，且 Steam 社区资料可见性为公开。",
  "Steam profile was not found": "未找到该 Steam 资料，请检查绑定账号是否正确。",
  "This Steam profile has already received all available community awards":
    "当前 Steam 账号已获得全部可赠送的社区奖励。",
  "The target Steam account cannot be its own service account":
    "收礼账号不能同时作为服务账号，请选择其它服务账号。",
  "The selected service account does not have enough Steam points":
    "所选服务账号的可用 Steam 点数不足。",
  "The selected service account is not enabled": "所选服务账号不在启用列表中。",
  "Some selected community awards are no longer available":
    "部分所选社区奖励已不可赠送，请重新查询后再下单。",
  "You already have an unfinished community award order":
    "已有未完成的社区奖励订单，请先完成、取消或等待超时。",
  "Select at least one community award": "请至少选择一个社区奖励。",
  "Steam points are unavailable for all service accounts":
    "暂时无法读取任何服务账号的 Steam 点数，请检查 Cookie 或稍后重试。",
  "Steam points are unavailable for the selected service account":
    "暂时无法读取该服务账号的 Steam 点数。",
  "The service account cookie is invalid or expired":
    "服务账号 Cookie 已失效，请更新服务器上的奖励账号配置。",
  "Unable to read community awards from the service accounts":
    "暂时无法从服务账号读取社区奖励配置，请稍后重试。",
  "Order is not ready for community award delivery": "订单当前状态不可交付社区奖励。",
  "The service account used by this order is no longer enabled":
    "该订单使用的服务账号已不在启用列表中，无法继续交付。",
  "Award admin API is not configured": "服务器未配置 STEAM_ADMIN_TOKEN，管理接口不可用。",
  "Invalid admin token": "管理 token 无效。",
  "Only CNY is supported": "当前只支持人民币（CNY）定价。",
  "Steam loyalty store is unavailable; try again later":
    "Steam 点数商店暂时不可用，请稍后重试。",
  "Unable to obtain the Steam loyalty token for the service account":
    "无法获取服务账号的 Steam Loyalty token，请检查 Cookie 是否有效。",
  "Steam service cookie is invalid or expired; update the award account config":
    "奖励服务账号 Cookie 已失效，请更新服务器上的账号配置。",
  "Unable to read the Steam award account config":
    "无法读取社区奖励账号配置文件，请检查路径与权限。",
  "Steam award account config is not valid JSON":
    "社区奖励账号配置文件不是有效的 JSON。",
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
  steamPreviewModal: document.getElementById("steam-preview-modal"),
  steamPreviewClose: document.getElementById("steam-preview-close"),
  steamPreviewAvatar: document.getElementById("steam-preview-avatar"),
  steamPreviewName: document.getElementById("steam-preview-name"),
  steamPreviewId: document.getElementById("steam-preview-id"),
  steamPreviewLink: document.getElementById("steam-preview-link"),
  steamPreviewError: document.getElementById("steam-preview-error"),
  steamPreviewCancel: document.getElementById("steam-preview-cancel"),
  steamPreviewConfirm: document.getElementById("steam-preview-confirm"),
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
  shopSection: document.getElementById("shop-section"),
  shopSelling: document.getElementById("shop-selling"),
  shopStatus: document.getElementById("shop-status"),
  giftEligibility: document.getElementById("gift-eligibility"),
  gameSearchForm: document.getElementById("game-search-form"),
  gameQuery: document.getElementById("game-query"),
  gameSearchBtn: document.getElementById("game-search-btn"),
  gameFeaturedBtn: document.getElementById("game-featured-btn"),
  gameCatalogBtn: document.getElementById("game-catalog-btn"),
  gamePager: document.getElementById("game-pager"),
  gamePageLabel: document.getElementById("game-page-label"),
  gamePrevBtn: document.getElementById("game-prev-btn"),
  gameNextBtn: document.getElementById("game-next-btn"),
  gameList: document.getElementById("game-list"),
  orderMessage: document.getElementById("order-message"),
  ordersStatus: document.getElementById("orders-status"),
  ordersList: document.getElementById("orders-list"),
  awardsSection: document.getElementById("awards-section"),
  awardsStatus: document.getElementById("awards-status"),
  awardsRefreshBtn: document.getElementById("awards-refresh-btn"),
  awardsOffer: document.getElementById("awards-offer"),
  awardsEmpty: document.getElementById("awards-empty"),
  awardProviderPicker: document.getElementById("award-provider-picker"),
  awardsTarget: document.getElementById("awards-target"),
  awardModal: document.getElementById("award-modal"),
  awardModalClose: document.getElementById("award-modal-close"),
  awardTargetLine: document.getElementById("award-target-line"),
  awardModalError: document.getElementById("award-modal-error"),
  awardCard: document.getElementById("award-card"),
  awardCardGrid: document.getElementById("award-card-grid"),
  awardProviderList: document.getElementById("award-provider-list"),
  awardProviderHint: document.getElementById("award-provider-hint"),
  awardBalanceValue: document.getElementById("award-balance-value"),
  awardConfirmBalanceValue: document.getElementById("award-confirm-balance-value"),
  awardConfirmPanel: document.getElementById("award-confirm-panel"),
  awardConfirmArt: document.getElementById("award-confirm-art"),
  awardConfirmText: document.getElementById("award-confirm-text"),
  awardConfirmPrice: document.getElementById("award-confirm-price"),
  awardConfirmError: document.getElementById("award-confirm-error"),
  awardConfirmBack: document.getElementById("award-confirm-back"),
  awardSubmitBtn: document.getElementById("award-submit-btn"),
  awardSuccessPanel: document.getElementById("award-success-panel"),
  awardSuccessArt: document.getElementById("award-success-art"),
  awardSuccessDetail: document.getElementById("award-success-detail"),
  awardSuccessClose: document.getElementById("award-success-close"),
  awardsSummary: document.getElementById("awards-summary"),
  awardsOrderBtn: document.getElementById("awards-order-btn"),
  awardOrdersStatus: document.getElementById("award-orders-status"),
  awardOrdersList: document.getElementById("award-orders-list"),
  awardsAdminSection: document.getElementById("awards-admin-section"),
  awardsAdminStatus: document.getElementById("awards-admin-status"),
  awardsAdminToken: document.getElementById("awards-admin-token"),
  awardsAdminLoadBtn: document.getElementById("awards-admin-load-btn"),
  awardsAdminSaveBtn: document.getElementById("awards-admin-save-btn"),
  awardsFreeMode: document.getElementById("awards-free-mode"),
  awardsPrice: document.getElementById("awards-price"),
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

const ORDER_STATUS_LABELS = {
  pending_payment: "待支付",
  paid: "已支付 · 待赠送",
  gifted: "已赠送",
  cancelled: "已取消",
};

const AWARD_ORDER_STATUS_LABELS = {
  pending_payment: "待支付",
  paid: "已支付 · 待交付",
  delivered: "已交付",
  partially_delivered: "部分交付",
  failed: "交付失败",
  cancelled: "已取消",
};

const AWARD_ITEM_STATUS_LABELS = {
  pending: "待交付",
  sent: "已赠送",
  failed: "失败",
};

const AWARD_PROVIDER_REASON_LABELS = {
  ok: "点数充足",
  insufficient_points: "可用点数不足",
  target_is_provider: "收礼账号不能作为服务账号",
  cookie_expired: "服务账号 Cookie 已失效",
  points_unavailable: "无法读取服务账号点数",
};

// Steam 个人资料社区奖励的官方图标；hover 时尝试切换 animated 版本（与 Steam 弹窗一致）。
const AWARD_IMAGE_BASE =
  "https://store.steampowered.com/public/images/loyalty/reactions";
const AWARD_IMAGE_FALLBACK =
  "data:image/svg+xml," +
  encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 80 80">' +
      '<circle cx="40" cy="40" r="34" fill="#66c0f4" opacity=".25"/>' +
      '<circle cx="40" cy="40" r="24" fill="#66c0f4" opacity=".35"/>' +
      "</svg>",
  );

function awardImageUrl(reactionid, animated = false) {
  return `${AWARD_IMAGE_BASE}/${animated ? "animated" : "still"}/${reactionid}.png`;
}

const ADMIN_TOKEN_STORAGE_KEY = "steamnest.adminToken";

const CURRENCY_SYMBOLS = {
  CNY: "¥",
  USD: "$",
  EUR: "€",
  GBP: "£",
  JPY: "¥",
};

const GAME_PAGE_SIZE = 20;

// 付费服务开关的本地默认值；无法从 /features 确认时按关闭处理更安全。
const FEATURE_DEFAULTS = {
  game_shop: false,
  community_rewards: false,
};

const state = {
  token: localStorage.getItem(STORAGE_KEYS.token),
  username: localStorage.getItem(STORAGE_KEYS.username) || "",
  expiresAt: localStorage.getItem(STORAGE_KEYS.expiresAt) || "",
  features: { ...FEATURE_DEFAULTS },
  steamAccount: null,
  steamLoaded: false,
  steamPreview: null,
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
  games: [],
  gamesLoaded: false,
  gamesMode: "featured",
  gamesSource: "steam",
  gamesPage: 1,
  gamesPageSize: GAME_PAGE_SIZE,
  gamesTotal: 0,
  gamesQuery: "",
  orders: [],
  ordersLoaded: false,
  giftEligibility: null,
  giftEligibilityLoaded: false,
  awardsOffer: null,
  awardsOfferLoaded: false,
  awardsError: null,
  awardSelected: new Set(),
  awardProviderId: null,
  awardStep: "select",
  awardOrders: [],
  awardOrdersLoaded: false,
  awardsBusy: false,
  adminPricing: null,
};

class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

function featureEnabled(key) {
  const value = state.features[key];
  return typeof value === "boolean" ? value : Boolean(FEATURE_DEFAULTS[key]);
}

async function loadFeatures() {
  try {
    const data = await request("/features");
    const features =
      data && typeof data.features === "object" && data.features !== null
        ? data.features
        : {};
    state.features = { ...FEATURE_DEFAULTS };
    for (const key of Object.keys(FEATURE_DEFAULTS)) {
      if (typeof features[key] === "boolean") {
        state.features[key] = features[key];
      }
    }
  } catch {
    // 无法确认开关时关闭付费服务是更安全的方向。
    state.features = { ...FEATURE_DEFAULTS };
  }
}

function describeValidationItem(item) {
  const loc = Array.isArray(item.loc) ? item.loc : [];
  const field = loc.length ? loc[loc.length - 1] : "";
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
  if (field === "app_id") {
    return "请选择有效的 Steam 游戏。";
  }
  if (loc.includes("provider_steam_id")) {
    return "请选择有效的服务账号。";
  }
  if (loc.includes("reactionids")) {
    return "请至少选择一个有效的社区奖励。";
  }
  if (field === "message") {
    return "礼物留言最多 512 个字符。";
  }
  if (field === "signature") {
    return "礼物签名最多 128 个字符。";
  }
  return item.msg || "参数不合法。";
}

function describeEligibilityError(detail) {
  if (typeof detail !== "string") {
    return null;
  }
  const required = detail.match(
    /^The service account friendship is too recent to send gifts \(requires (\d+) days\)$/,
  );
  if (required) {
    return `赠送资格不足：服务账号与当前 Steam 账号需成为好友满 ${required[1]} 天。`;
  }
  return null;
}

function describeError(payload, status) {
  const detail = payload && payload.detail;

  if (typeof detail === "string") {
    return describeEligibilityError(detail) || ERROR_MESSAGES[detail] || detail;
  }

  if (Array.isArray(detail) && detail.length > 0) {
    return [...new Set(detail.map(describeValidationItem))].join(" ");
  }

  return `请求失败（HTTP ${status}）。`;
}

async function request(path, { method = "GET", body, token, headers: extraHeaders } = {}) {
  const headers = { Accept: "application/json" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  if (extraHeaders) {
    Object.assign(headers, extraHeaders);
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
  // 定价管理使用独立 token，与 Steam 绑定无关。
  els.awardsAdminSection.classList.toggle("hidden", !loggedIn);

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
  // 确认弹窗只服务于一次绑定操作；状态刷新时关闭，避免展示过期资料。
  closeSteamPreview();
  if (!state.steamLoaded) {
    els.steamStatus.textContent = "正在检查绑定状态…";
    els.steamForm.classList.add("hidden");
    els.steamBound.classList.add("hidden");
    els.friendRequestSection.classList.add("hidden");
    els.friendsSection.classList.add("hidden");
    els.giftsSection.classList.add("hidden");
    els.shopSection.classList.add("hidden");
    els.awardsSection.classList.add("hidden");
    return;
  }

  const account = state.steamAccount;
  els.steamStatus.textContent = account ? "已绑定" : "未绑定";
  els.steamForm.classList.toggle("hidden", Boolean(account));
  els.steamBound.classList.toggle("hidden", !account);
  els.friendRequestSection.classList.toggle("hidden", !account);
  els.friendsSection.classList.toggle("hidden", !account);
  els.giftsSection.classList.toggle("hidden", !account);
  els.shopSection.classList.toggle("hidden", !account);
  // 荣誉页登录后即可查看；未绑定 Steam 时只禁用最终付费。
  els.awardsSection.classList.remove("hidden");

  if (!account) {
    state.awardsOffer = null;
    state.awardsOfferLoaded = false;
    state.awardSelected = new Set();
    state.awardProviderId = null;
    closeAwardModal();
    updateAwardOrderButton();
    return;
  }

  renderFriendRequest();
  renderGiftEligibility();

  els.steamIdValue.textContent = account.steam_id;
  const boundAt = account.bound_at ? new Date(account.bound_at) : null;
  els.steamBoundAt.textContent = boundAt && !Number.isNaN(boundAt.getTime())
    ? `绑定时间：${boundAt.toLocaleString("zh-CN")}`
    : "";

  renderFriends();
  renderGifts();
  renderShop();
  renderAwards();
  renderAwardOrders();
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

function formatDateTime(value) {
  const date = value ? new Date(value) : null;
  return date && !Number.isNaN(date.getTime()) ? date.toLocaleString("zh-CN") : "";
}

function formatGamePrice(price) {
  if (!price) {
    return "以下单时价格为准";
  }
  if (price.final_formatted) {
    return price.discount_percent ? `${price.final_formatted}（-${price.discount_percent}%）` : price.final_formatted;
  }
  if (price.final_cents === null || price.final_cents === undefined) {
    return "暂无价格";
  }
  const symbol = CURRENCY_SYMBOLS[price.currency] || (price.currency ? `${price.currency} ` : "");
  const amount = `${symbol}${(price.final_cents / 100).toFixed(2)}`;
  return price.discount_percent ? `${amount}（-${price.discount_percent}%）` : amount;
}

function formatOrderPrice(order) {
  if (order.price_formatted) {
    return order.price_formatted;
  }
  const symbol = CURRENCY_SYMBOLS[order.currency] || (order.currency ? `${order.currency} ` : "");
  return `${symbol}${(order.price_cents / 100).toFixed(2)}`;
}

function describeGamesMode() {
  if (state.gamesMode === "featured") {
    return "Steam 推荐";
  }
  if (state.gamesMode === "search") {
    return `搜索「${state.gamesQuery}」`;
  }
  return "Steam 游戏大全";
}

function renderGiftEligibility() {
  if (!els.giftEligibility) {
    return;
  }
  els.giftEligibility.className = "hint gift-eligibility";

  if (!state.steamAccount) {
    els.giftEligibility.textContent = "";
    els.giftEligibility.classList.add("hidden");
    return;
  }

  if (!state.giftEligibilityLoaded) {
    els.giftEligibility.textContent = "赠送资格：正在检查…";
    return;
  }

  const eligibility = state.giftEligibility;
  if (!eligibility) {
    els.giftEligibility.textContent = "赠送资格：检查失败，暂时无法确认。";
    els.giftEligibility.classList.add("eligibility-warn");
    return;
  }

  if (eligibility.reason === "check_disabled") {
    els.giftEligibility.textContent = "赠送资格：好友时长检查已关闭。";
    return;
  }

  if (eligibility.reason === "friend_since_unknown") {
    if (eligibility.eligible) {
      els.giftEligibility.textContent = "赠送资格：无法确认成为好友的时间，按当前配置允许下单。";
      els.giftEligibility.classList.add("eligibility-warn");
    } else {
      els.giftEligibility.textContent = "赠送资格：无法确认成为好友的时间，暂时无法下单赠送。";
      els.giftEligibility.classList.add("eligibility-blocked");
    }
    return;
  }

  if (eligibility.reason === "not_friend") {
    els.giftEligibility.textContent =
      "赠送资格：服务账号尚未添加当前 Steam 账号为好友，请先完成好友请求。";
    els.giftEligibility.classList.add("eligibility-blocked");
    return;
  }

  if (eligibility.reason === "friendship_too_recent") {
    const eligibleAt = eligibility.eligible_at ? new Date(eligibility.eligible_at) : null;
    const eligibleText = eligibleAt && !Number.isNaN(eligibleAt.getTime())
      ? `，预计 ${eligibleAt.toLocaleString("zh-CN")} 后可赠送`
      : "";
    const days = Number.isFinite(eligibility.friendship_days)
      ? eligibility.friendship_days
      : 0;
    els.giftEligibility.textContent =
      `赠送资格：已成为好友 ${days} 天，需满 ${eligibility.required_friend_days} 天${eligibleText}。`;
    els.giftEligibility.classList.add("eligibility-blocked");
    return;
  }

  const days = Number.isFinite(eligibility.friendship_days)
    ? eligibility.friendship_days
    : null;
  els.giftEligibility.textContent = days === null
    ? "赠送资格：已满足。"
    : `赠送资格：已满足（已成为好友 ${days} 天，需满 ${eligibility.required_friend_days} 天）。`;
  els.giftEligibility.classList.add("eligibility-ok");
}

function renderShop() {
  // 游戏出售关闭时隐藏整个售卖区，但保留「我的订单」的查看与履约操作。
  if (!featureEnabled("game_shop")) {
    state.games = [];
    els.shopSelling.classList.add("hidden");
    els.gameList.replaceChildren();
    els.gamePager.classList.add("hidden");
    els.shopStatus.textContent = "游戏出售服务暂未开放。";
    return;
  }

  els.shopSelling.classList.remove("hidden");
  els.gameList.replaceChildren();

  if (!state.gamesLoaded) {
    els.shopStatus.textContent = "选择「推荐游戏」或浏览「游戏大全」，支付后由服务账号赠送。";
    els.gamePager.classList.add("hidden");
    return;
  }

  const modeText = describeGamesMode();
  const sourceText = state.gamesSource === "catalog" ? "本地目录" : "Steam 商店";

  if (!state.games.length) {
    els.shopStatus.textContent = `${modeText}：没有找到游戏。`;
    els.gamePager.classList.add("hidden");
    return;
  }

  els.shopStatus.textContent = `${modeText} · ${state.gamesTotal} 个结果（${sourceText}）`;

  const totalPages = Math.max(1, Math.ceil(state.gamesTotal / state.gamesPageSize));
  // 商店搜索失败时会回退到本地目录，这时同样需要分页。
  const showPager = state.gamesSource === "catalog";
  els.gamePager.classList.toggle("hidden", !showPager);
  if (showPager) {
    els.gamePageLabel.textContent = `第 ${state.gamesPage} / ${totalPages} 页`;
    els.gamePrevBtn.disabled = state.gamesPage <= 1;
    els.gameNextBtn.disabled = state.gamesPage >= totalPages;
  }

  for (const game of state.games) {
    const item = document.createElement("li");
    item.className = "game-item";

    const cover = document.createElement("span");
    cover.className = "game-cover";
    if (game.image_url) {
      const image = document.createElement("img");
      image.src = game.image_url.replace(/^http:/, "https:");
      image.alt = "";
      image.loading = "lazy";
      image.addEventListener("error", () => {
        image.remove();
        cover.textContent = (game.name || "S").slice(0, 1).toUpperCase();
      });
      cover.appendChild(image);
    } else {
      cover.textContent = (game.name || "S").slice(0, 1).toUpperCase();
    }

    const meta = document.createElement("div");
    meta.className = "game-meta";
    const name = document.createElement("strong");
    name.textContent = game.name || `App ${game.app_id}`;
    name.title = game.name || "";
    const price = document.createElement("small");
    price.textContent = `价格：${formatGamePrice(game.price)}`;
    const stock = document.createElement("small");
    stock.textContent = game.available_gifts > 0
      ? `服务账号库存：${game.available_gifts} 份`
      : "服务账号库存暂无该游戏礼物，下单可能失败";
    if (!(game.available_gifts > 0)) {
      stock.className = "game-stock-empty";
    }
    meta.append(name, price, stock);

    const buyButton = document.createElement("button");
    buyButton.className = "btn steam game-buy-btn";
    buyButton.type = "button";
    buyButton.textContent = "购买并赠送";
    const eligibilityBlocked = Boolean(
      state.giftEligibilityLoaded
        && state.giftEligibility
        && !state.giftEligibility.eligible,
    );
    buyButton.disabled = eligibilityBlocked;
    if (eligibilityBlocked) {
      buyButton.title = "赠送资格未满足，暂时无法下单";
    }
    buyButton.addEventListener("click", () => {
      void onBuyGame(game, buyButton);
    });

    item.append(cover, meta, buyButton);
    els.gameList.appendChild(item);
  }
}

function renderOrders() {
  els.ordersList.replaceChildren();

  if (!state.ordersLoaded) {
    els.ordersStatus.textContent = "我的订单：尚未加载。";
    return;
  }

  if (!state.orders.length) {
    els.ordersStatus.textContent = "我的订单：暂无订单。";
    return;
  }

  els.ordersStatus.textContent = `我的订单：共 ${state.orders.length} 笔`;

  for (const order of state.orders) {
    const item = document.createElement("li");
    item.className = "gift-item order-item";

    const header = document.createElement("header");
    const title = document.createElement("strong");
    title.textContent = order.game_name || `App ${order.app_id}`;
    const statusPill = document.createElement("span");
    statusPill.className = `status-pill ${order.status}`;
    statusPill.textContent = ORDER_STATUS_LABELS[order.status] || order.status;
    header.append(title, statusPill);

    const detail = document.createElement("small");
    const createdText = formatDateTime(order.created_at);
    detail.textContent =
      `${formatOrderPrice(order)} · 收礼 SteamID64：${order.recipient_steam_id}${createdText ? ` · ${createdText}` : ""}`;

    item.append(header, detail);

    if (order.message) {
      const message = document.createElement("small");
      message.textContent = `留言：${order.message}`;
      item.appendChild(message);
    }

    if (order.error) {
      const error = document.createElement("small");
      error.className = "gift-error";
      error.textContent = describeEligibilityError(order.error)
        || ERROR_MESSAGES[order.error]
        || order.error;
      item.appendChild(error);
    }

    const actions = document.createElement("div");
    actions.className = "friend-request-actions order-actions";

    if (order.status === "pending_payment") {
      const payButton = document.createElement("button");
      payButton.className = "btn steam";
      payButton.type = "button";
      payButton.textContent = "支付";
      payButton.addEventListener("click", () => {
        void onPayOrder(order, payButton);
      });

      const cancelButton = document.createElement("button");
      cancelButton.className = "btn ghost";
      cancelButton.type = "button";
      cancelButton.textContent = "取消订单";
      cancelButton.addEventListener("click", () => {
        void onCancelOrder(order, cancelButton);
      });

      actions.append(payButton, cancelButton);
    } else if (order.status === "paid") {
      const retryButton = document.createElement("button");
      retryButton.className = "btn steam";
      retryButton.type = "button";
      retryButton.textContent = "重试赠送";
      retryButton.addEventListener("click", () => {
        void onRetryOrder(order, retryButton);
      });
      actions.appendChild(retryButton);
    }

    if (actions.childElementCount) {
      item.appendChild(actions);
    }
    els.ordersList.appendChild(item);
  }
}

function replaceOrder(updated) {
  const index = state.orders.findIndex((order) => order.id === updated.id);
  if (index >= 0) {
    state.orders[index] = updated;
  } else {
    state.orders.unshift(updated);
  }
  state.ordersLoaded = true;
  renderOrders();
}

// --- Steam 社区奖励（需求 10） ---

function formatCents(cents, currency) {
  const symbol = CURRENCY_SYMBOLS[currency] || (currency ? `${currency} ` : "");
  return `${symbol}${((Number(cents) || 0) / 100).toFixed(2)}`;
}

function awardCatalog() {
  const offer = state.awardsOffer;
  if (!offer) {
    return [];
  }
  // 新接口返回包含已获得奖励的完整目录；旧数据只返回仍可赠送的 awards。
  if (Array.isArray(offer.award_catalog) && offer.award_catalog.length) {
    return offer.award_catalog.map((award) => ({
      ...award,
      obtained: Boolean(award.obtained),
    }));
  }
  return (offer.awards || []).map((award) => ({ ...award, obtained: false }));
}

function availableAwards() {
  return awardCatalog().filter((award) => !award.obtained);
}

function selectedAwards() {
  return availableAwards().filter((award) => state.awardSelected.has(award.reactionid));
}

function selectedAwardPoints() {
  return selectedAwards().reduce((total, award) => total + (award.points_cost || 0), 0);
}

function currentAwardProvider() {
  const offer = state.awardsOffer;
  if (!offer) {
    return null;
  }
  return offer.providers.find((item) => item.steam_id === state.awardProviderId) || null;
}

function awardProviderBlockReason(provider) {
  if (!provider) {
    return "请选择服务账号";
  }
  if (provider.points === null || provider.available_points === null) {
    return AWARD_PROVIDER_REASON_LABELS[provider.reason] || "无法读取服务账号点数";
  }
  if (
    provider.reason === "target_is_provider" ||
    provider.reason === "cookie_expired" ||
    provider.reason === "points_unavailable"
  ) {
    return AWARD_PROVIDER_REASON_LABELS[provider.reason] || provider.reason;
  }
  return null;
}

function awardProviderHardBlocked(provider) {
  return Boolean(
    provider
      && (
        provider.points === null
        || provider.available_points === null
        || provider.reason === "target_is_provider"
        || provider.reason === "cookie_expired"
        || provider.reason === "points_unavailable"
      ),
  );
}

function awardProviderAvailable(provider) {
  return provider && provider.available_points !== null
    ? Number(provider.available_points) || 0
    : 0;
}

function awardPriceText(points, offer = state.awardsOffer) {
  if (!offer) {
    return "";
  }
  const listPrice = points > 0
    ? Math.ceil((points * offer.price_cents_per_1000_points) / 1000)
    : 0;
  const actualPrice = offer.free_mode ? 0 : listPrice;
  return offer.free_mode
    ? `测试期免费（原价 ${formatCents(listPrice, offer.currency)}）`
    : `实付 ${formatCents(actualPrice, offer.currency)}（原价 ${formatCents(listPrice, offer.currency)}）`;
}

function targetAwardName(offer) {
  if (!offer) {
    return "";
  }
  return offer.target.personaname || offer.target.steam_id;
}

function updateAwardOrderButton() {
  const offer = state.awardsOffer;
  const provider = currentAwardProvider();
  const points = selectedAwardPoints();
  const blocked = awardProviderBlockReason(provider);
  const enoughPoints = Boolean(provider) && !blocked && awardProviderAvailable(provider) >= points;
  const disabled = Boolean(
    state.awardsBusy || !offer || blocked || !provider || points <= 0 || !enoughPoints,
  );
  els.awardsOrderBtn.disabled = disabled;
  els.awardsOrderBtn.textContent = state.awardsBusy ? "处理中…" : "继续";
}

function updateAwardsSummary() {
  const offer = state.awardsOffer;
  if (!offer) {
    els.awardsSummary.textContent = "";
    return;
  }

  const selected = selectedAwards();
  const available = availableAwards();
  const points = selectedAwardPoints();
  const provider = currentAwardProvider();
  const blocked = awardProviderBlockReason(provider);
  const availablePoints = awardProviderAvailable(provider);
  let line = `已选 ${selected.length}/${available.length} 个奖励 · 需要 ${points} 点 · ${awardPriceText(points, offer)}`;
  if (blocked) {
    line += ` · ${blocked}`;
  } else if (provider && availablePoints < points) {
    line += ` · 可用点数不足（差 ${points - availablePoints} 点）`;
  }
  els.awardsSummary.textContent = line;

  const balanceText = provider && provider.available_points !== null
    ? `${availablePoints.toLocaleString("zh-CN")} 点`
    : "—";
  els.awardBalanceValue.textContent = balanceText;
  els.awardConfirmBalanceValue.textContent = balanceText;
  els.awardProviderHint.textContent = provider
    ? `${provider.nickname || provider.steam_id} · ${blocked || `可用 ${balanceText}`}`
    : "选择点数来源";
  updateAwardOrderButton();
}

function updateAwardProviderSelectionStyles() {
  for (const button of els.awardProviderList.querySelectorAll(".award-provider-option")) {
    const selected = button.dataset.providerId === state.awardProviderId;
    button.classList.toggle("selected", selected);
    button.setAttribute("aria-pressed", String(selected));
  }
}

function renderAwardProviders() {
  els.awardProviderList.replaceChildren();
  const offer = state.awardsOffer;
  if (!offer) {
    return;
  }

  for (const provider of offer.providers) {
    const item = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "award-provider-option";
    button.dataset.providerId = provider.steam_id;

    const blocked = awardProviderBlockReason(provider);
    const hardBlocked = awardProviderHardBlocked(provider);
    button.disabled = hardBlocked;

    const avatar = document.createElement("span");
    avatar.className = "award-provider-avatar";
    if (provider.avatar_url) {
      const image = document.createElement("img");
      image.src = provider.avatar_url;
      image.alt = "";
      image.loading = "lazy";
      image.addEventListener("error", () => {
        image.remove();
        avatar.textContent = (provider.nickname || provider.steam_id).slice(0, 1).toUpperCase();
      });
      avatar.appendChild(image);
    } else {
      avatar.textContent = (provider.nickname || provider.steam_id).slice(0, 1).toUpperCase();
    }

    const name = document.createElement("span");
    name.className = "award-provider-name";
    name.textContent = provider.nickname || provider.steam_id;

    const points = document.createElement("span");
    points.className = "award-provider-points";
    points.textContent = provider.points === null
      ? "点数不可用"
      : `可用 ${awardProviderAvailable(provider).toLocaleString("zh-CN")} 点`;

    button.append(avatar, name, points);
    button.title = blocked
      ? `${provider.nickname || provider.steam_id}：${blocked}`
      : `${provider.nickname || provider.steam_id}：${points.textContent}（已占用 ${provider.reserved_points} 点）`;
    button.addEventListener("click", () => {
      if (button.disabled) {
        return;
      }
      state.awardProviderId = provider.steam_id;
      updateAwardProviderSelectionStyles();
      updateAwardsSummary();
    });

    item.appendChild(button);
    els.awardProviderList.appendChild(item);
  }

  updateAwardProviderSelectionStyles();
}

function awardCoinNode() {
  const coin = document.createElement("span");
  coin.className = "award-card-coin";
  coin.setAttribute("aria-hidden", "true");
  coin.innerHTML =
    '<svg viewBox="0 0 32 32" fill="none">' +
    '<circle cx="16" cy="16" r="15" fill="#BDCCDB"></circle>' +
    '<circle cx="16" cy="16" r="13.4" fill="#98A8B7"></circle>' +
    '<circle cx="16" cy="16" r="10.4" fill="#5792C8"></circle>' +
    '<circle cx="20.6" cy="13.9" r="4" fill="#BDCCDB"></circle>' +
    "</svg>";
  return coin;
}

function renderAwardCards() {
  els.awardCardGrid.replaceChildren();
  const catalog = awardCatalog();
  if (!catalog.length) {
    const empty = document.createElement("p");
    empty.className = "award-card-empty";
    empty.textContent = "没有可赠送的社区奖励。";
    els.awardCardGrid.appendChild(empty);
    return;
  }

  for (const award of catalog) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "award-card-item";
    button.dataset.reactionId = award.reactionid;
    button.setAttribute("role", "option");
    button.setAttribute(
      "aria-selected",
      String(!award.obtained && state.awardSelected.has(award.reactionid)),
    );
    button.disabled = award.obtained;
    if (award.obtained) {
      button.classList.add("obtained");
    } else if (state.awardSelected.has(award.reactionid)) {
      button.classList.add("selected");
    }

    const art = document.createElement("span");
    art.className = "award-card-art";
    const image = document.createElement("img");
    const stillImage = awardImageUrl(award.reactionid);
    const animatedImage = awardImageUrl(award.reactionid, true);
    image.src = stillImage;
    image.alt = "";
    image.loading = "lazy";
    image.addEventListener("error", () => {
      if (image.dataset.animated === "1") {
        // 并非所有奖励都有动态图标；失败时退回静态图标。
        image.dataset.animated = "0";
        image.src = stillImage;
        return;
      }
      image.src = AWARD_IMAGE_FALLBACK;
    });
    if (!award.obtained) {
      // 与 Steam 弹窗一致：hover 时使用动态图标。
      button.addEventListener("mouseenter", () => {
        image.dataset.animated = "1";
        image.src = animatedImage;
      });
      button.addEventListener("mouseleave", () => {
        image.dataset.animated = "0";
        image.src = stillImage;
      });
    }
    art.appendChild(image);

    const title = document.createElement("span");
    title.className = "award-card-title";
    title.textContent = award.title || `社区奖励 ${award.reactionid}`;

    const cost = document.createElement("span");
    cost.className = "award-card-cost";
    cost.append(awardCoinNode(), document.createTextNode(String(award.points_cost ?? 0)));

    const awardTitle = award.title || `社区奖励 ${award.reactionid}`;
    button.setAttribute(
      "aria-label",
      `${awardTitle}，${award.points_cost ?? 0} 点${award.obtained ? "，已获得" : ""}`,
    );

    button.append(art, title, cost);

    if (award.obtained) {
      const badge = document.createElement("span");
      badge.className = "award-card-obtained-badge";
      badge.textContent = "已获得";
      const check = document.createElement("span");
      check.className = "award-card-check";
      check.setAttribute("aria-hidden", "true");
      check.innerHTML =
        '<svg viewBox="0 0 24 24" fill="none"><path fill="currentColor" fill-rule="evenodd" clip-rule="evenodd" d="M12 24C18.627 24 24 18.627 24 12S18.627 0 12 0 0 5.373 0 12s5.373 12 12 12Zm-1.042-6.746 7.846-7.216-2.031-2.208-6.702 6.164-2.36-2.754-2.278 1.952 3.37 3.934c.265.309.644.497 1.05.521a1.53 1.53 0 0 0 1.105-.393Z"></path></svg>';
      button.append(check, badge);
    }

    button.addEventListener("click", () => {
      if (award.obtained) {
        return;
      }
      if (state.awardSelected.has(award.reactionid)) {
        state.awardSelected.delete(award.reactionid);
      } else {
        state.awardSelected.add(award.reactionid);
      }
      const selected = state.awardSelected.has(award.reactionid);
      button.classList.toggle("selected", selected);
      button.setAttribute("aria-selected", String(selected));
      updateAwardsSummary();
    });

    els.awardCardGrid.appendChild(button);
  }
}

function renderAwards() {
  const offer = state.awardsOffer;

  // 荣誉页本身始终可用：没有数据时展示空状态，只禁用最终赠送。
  if (!state.awardsOfferLoaded || !offer) {
    els.awardsOffer.classList.remove("hidden");
    els.awardProviderPicker.classList.add("hidden");
    els.awardCardGrid.classList.add("hidden");
    els.awardsEmpty.classList.remove("hidden");
    if (state.awardsError) {
      els.awardsEmpty.textContent = state.awardsError;
    } else if (state.steamAccount) {
      els.awardsEmpty.textContent = "点击「查询可赠送荣誉」，读取这个账号还能收到的荣誉。";
    } else {
      els.awardsEmpty.textContent = "绑定 Steam 账号后，这里会显示可赠送的荣誉";
    }
    closeAwardModal();
    if (!state.awardsOfferLoaded) {
      els.awardsStatus.textContent =
        "点击「查询可赠送荣誉」读取当前绑定账号仍可获得的社区荣誉。";
    }
    return;
  }

  els.awardsOffer.classList.remove("hidden");
  els.awardsEmpty.classList.add("hidden");
  els.awardProviderPicker.classList.remove("hidden");
  els.awardCardGrid.classList.remove("hidden");
  const targetName = offer.target.personaname
    ? `${offer.target.personaname}（${offer.target.steam_id}）`
    : offer.target.steam_id;
  els.awardsStatus.textContent = offer.free_mode
    ? `收礼账号：${targetName} · 测试期免费`
    : `收礼账号：${targetName}`;
  const remaining = availableAwards().length;
  els.awardsTarget.textContent =
    `收礼 SteamID64：${offer.target.steam_id} · 资料公开 · 剩余可赠 ${remaining} 个奖励`;
  els.awardTargetLine.textContent =
    `赠送给 ${targetAwardName(offer)}（${offer.target.steam_id}）· 剩余可赠 ${remaining} 个奖励`;

  // 绑定状态或刷新后，确保当前服务账号仍然存在且可读取点数。
  // 注意：insufficient_points 只表示不足以覆盖「全部」剩余奖励，
  // 用户只勾选部分奖励时仍可选择该账号，由底部汇总提示差额。
  const provider = currentAwardProvider();
  if (!provider || awardProviderHardBlocked(provider)) {
    const fallback = offer.providers.find((item) => !awardProviderHardBlocked(item))
      || offer.providers[0]
      || null;
    state.awardProviderId = fallback ? fallback.steam_id : null;
  }

  renderAwardProviders();
  renderAwardCards();
  updateAwardsSummary();
}

// 台账常驻页面，只有「确认」和「结果」两步需要弹层。
function showAwardStep(step) {
  state.awardStep = step;
  els.awardConfirmPanel.classList.toggle("hidden", step !== "confirm");
  els.awardSuccessPanel.classList.toggle("hidden", step !== "success");
  els.awardModalError.textContent = "";

  if (step === "select") {
    if (els.awardModal.open) {
      els.awardModal.close();
    }
    document.body.classList.remove("award-modal-open");
    return;
  }

  if (!els.awardModal.open) {
    els.awardModal.showModal();
  }
  document.body.classList.add("award-modal-open");
}

// 查询成功后不再弹层：直接展示台账。
function openAwardModal() {
  if (!state.awardsOffer) {
    return;
  }
  els.awardConfirmError.textContent = "";
  showAwardStep("select");
}

function closeAwardModal() {
  if (els.awardModal.open) {
    els.awardModal.close();
  }
  document.body.classList.remove("award-modal-open");
  els.awardConfirmError.textContent = "";
  els.awardModalError.textContent = "";
  els.awardConfirmPanel.classList.add("hidden");
  els.awardSuccessPanel.classList.add("hidden");
  state.awardStep = "select";
}

function renderAwardConfirm() {
  const offer = state.awardsOffer;
  const provider = currentAwardProvider();
  const selected = selectedAwards();
  const points = selectedAwardPoints();
  if (!offer || !provider || !selected.length) {
    return;
  }

  els.awardConfirmArt.replaceChildren();
  els.awardConfirmArt.classList.toggle("many", selected.length > 1);
  for (const award of selected) {
    const figure = document.createElement("figure");
    const image = document.createElement("img");
    image.src = awardImageUrl(award.reactionid);
    image.alt = "";
    image.addEventListener("error", () => {
      image.src = AWARD_IMAGE_FALLBACK;
    });
    const caption = document.createElement("figcaption");
    caption.textContent = award.title || `社区奖励 ${award.reactionid}`;
    figure.append(image, caption);
    els.awardConfirmArt.appendChild(figure);
  }

  const targetName = targetAwardName(offer);
  if (selected.length === 1) {
    const title = selected[0].title || `社区奖励 ${selected[0].reactionid}`;
    els.awardConfirmText.textContent =
      `请确认您想使用 ${points} 点为 ${targetName} 送出「${title}」奖励。`;
  } else {
    const titles = selected
      .map((award) => award.title || `社区奖励 ${award.reactionid}`)
      .join("、");
    els.awardConfirmText.textContent =
      `请确认您想使用 ${points} 点为 ${targetName} 送出 ${selected.length} 个奖励：${titles}。`;
  }
  els.awardConfirmPrice.textContent =
    `${awardPriceText(points, offer)} · 服务账号 ${provider.nickname || provider.steam_id}`;
  els.awardConfirmError.textContent = "";
  updateAwardsSummary();
}

function renderAwardSuccess(order) {
  const offer = state.awardsOffer;
  const selected = selectedAwards();
  els.awardSuccessArt.replaceChildren();
  for (const award of selected) {
    const image = document.createElement("img");
    image.src = awardImageUrl(award.reactionid);
    image.alt = award.title || `社区奖励 ${award.reactionid}`;
    image.title = award.title || `社区奖励 ${award.reactionid}`;
    image.addEventListener("error", () => {
      image.src = AWARD_IMAGE_FALLBACK;
    });
    els.awardSuccessArt.appendChild(image);
  }

  const status = AWARD_ORDER_STATUS_LABELS[order.status] || order.status;
  const targetName = offer ? targetAwardName(offer) : order.target_steam_id;
  els.awardSuccessDetail.textContent =
    `${targetName} · ${order.required_points} 点 · ${status}` +
    (order.provider_nickname || order.provider_steam_id
      ? ` · 服务账号 ${order.provider_nickname || order.provider_steam_id}`
      : "");
  showAwardStep("success");
}

function replaceAwardOrder(updated) {
  const index = state.awardOrders.findIndex((order) => order.id === updated.id);
  if (index >= 0) {
    state.awardOrders[index] = updated;
  } else {
    state.awardOrders.unshift(updated);
  }
  state.awardOrdersLoaded = true;
  renderAwardOrders();
}

function renderAwardOrders() {
  els.awardOrdersList.replaceChildren();

  if (!state.awardOrdersLoaded) {
    els.awardOrdersStatus.textContent = "我的奖励订单：尚未加载。";
    return;
  }

  if (!state.awardOrders.length) {
    els.awardOrdersStatus.textContent = "我的奖励订单：暂无订单。";
    return;
  }

  els.awardOrdersStatus.textContent = `我的奖励订单：共 ${state.awardOrders.length} 笔`;

  for (const order of state.awardOrders) {
    const item = document.createElement("li");
    item.className = "gift-item order-item";

    const header = document.createElement("header");
    const title = document.createElement("strong");
    title.textContent = order.target_personaname || order.target_steam_id;
    const statusPill = document.createElement("span");
    statusPill.className = `status-pill ${order.status}`;
    statusPill.textContent = AWARD_ORDER_STATUS_LABELS[order.status] || order.status;
    header.append(title, statusPill);

    const detail = document.createElement("small");
    const createdText = formatDateTime(order.created_at);
    const priceText = order.free_mode
      ? `免费（原价 ${formatCents(order.list_price_cents, order.currency)}）`
      : formatCents(order.price_cents, order.currency);
    detail.textContent =
      `${priceText} · ${order.required_points} 点 · 服务账号 ${order.provider_nickname || order.provider_steam_id}` +
      (createdText ? ` · ${createdText}` : "");
    item.append(header, detail);

    for (const award of order.items || []) {
      const line = document.createElement("small");
      line.className = award.status === "failed" ? "gift-error" : "award-order-item";
      const label = award.title || `社区奖励 ${award.reactionid}`;
      const status = AWARD_ITEM_STATUS_LABELS[award.status] || award.status;
      line.textContent = `${label} · ${award.points_cost} 点 · ${status}` +
        (award.error ? ` · ${ERROR_MESSAGES[award.error] || award.error}` : "");
      item.appendChild(line);
    }

    if (order.error) {
      const error = document.createElement("small");
      error.className = "gift-error";
      error.textContent = ERROR_MESSAGES[order.error] || order.error;
      item.appendChild(error);
    }

    const actions = document.createElement("div");
    actions.className = "friend-request-actions order-actions";
    if (order.status === "pending_payment") {
      const payButton = document.createElement("button");
      payButton.className = "btn steam";
      payButton.type = "button";
      payButton.textContent = "支付";
      payButton.addEventListener("click", () => {
        void onPayAwardOrder(order, payButton);
      });
      const cancelButton = document.createElement("button");
      cancelButton.className = "btn ghost";
      cancelButton.type = "button";
      cancelButton.textContent = "取消订单";
      cancelButton.addEventListener("click", () => {
        void onCancelAwardOrder(order, cancelButton);
      });
      actions.append(payButton, cancelButton);
    } else if (["paid", "partially_delivered", "failed"].includes(order.status)) {
      const retryButton = document.createElement("button");
      retryButton.className = "btn steam";
      retryButton.type = "button";
      retryButton.textContent = "重试交付";
      retryButton.addEventListener("click", () => {
        void onRetryAwardOrder(order, retryButton);
      });
      actions.appendChild(retryButton);
    }

    if (actions.childElementCount) {
      item.appendChild(actions);
    }
    els.awardOrdersList.appendChild(item);
  }
}

async function loadAwardsOffer({ silent = false } = {}) {
  if (!state.token) {
    return;
  }
  // 未绑定 Steam 时没有收礼账号，查询只给出提示；界面的最终付费保持禁用。
  if (!state.steamAccount) {
    if (!silent) {
      showMessage("请先绑定 Steam 账号。", "error");
    }
    return;
  }

  if (!silent) {
    clearMessage();
  }
  setButtonBusy(els.awardsRefreshBtn, true, "查询中…");
  els.awardsStatus.textContent = "正在查询社区奖励与服务账号 Steam 点数…";

  try {
    const data = await request("/steam/awards/offer", { token: state.token });
    state.awardsOffer = data;
    state.awardsOfferLoaded = true;
    state.awardsError = null;

    const remaining = (data.awards || []).map((award) => award.reactionid);
    if (silent && state.awardSelected.size) {
      const kept = [...state.awardSelected].filter((id) => remaining.includes(id));
      state.awardSelected = new Set(kept);
    } else {
      state.awardSelected = new Set(remaining);
    }
    if (!state.awardSelected.size) {
      state.awardSelected = new Set(remaining);
    }

    const previousProvider = (data.providers || []).find(
      (provider) => provider.steam_id === state.awardProviderId,
    );
    const fallbackProvider =
      (previousProvider && !awardProviderHardBlocked(previousProvider) ? previousProvider : null)
      || (data.providers || []).find((provider) => provider.selectable)
      || (data.providers || []).find((provider) => !awardProviderHardBlocked(provider))
      || (data.providers || [])[0]
      || null;
    state.awardProviderId = fallbackProvider ? fallbackProvider.steam_id : null;

    renderAwards();
    if (!silent) {
      showMessage(
        `可赠送 ${data.awards.length} 个社区奖励，共需 ${data.total_points} 点。`,
        "success",
      );
      openAwardModal();
    }
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    // 赠送成功后再次查询可能返回「已无剩余奖励」；保留成功卡片让用户确认结果。
    if (silent && state.awardStep === "success") {
      els.awardsStatus.textContent = error.message;
      return;
    }
    state.awardsOffer = null;
    state.awardsOfferLoaded = true;
    state.awardsError = error.message;
    state.awardSelected = new Set();
    state.awardProviderId = null;
    renderAwards();
    els.awardsStatus.textContent = error.message;
    if (!silent) {
      showMessage(error.message, "error");
    }
  } finally {
    setButtonBusy(els.awardsRefreshBtn, false);
  }
}

function openAwardConfirm() {
  const provider = currentAwardProvider();
  const blocked = awardProviderBlockReason(provider);
  const points = selectedAwardPoints();
  if (!provider || blocked || !points) {
    return;
  }
  if (awardProviderAvailable(provider) < points) {
    els.awardConfirmError.textContent = "所选服务账号的可用点数不足以支付所选奖励。";
    return;
  }
  renderAwardConfirm();
  showAwardStep("confirm");
}

async function onCreateAwardOrder() {
  const offer = state.awardsOffer;
  const provider = currentAwardProvider();
  if (!offer || !provider) {
    return;
  }

  const reactionids = selectedAwards().map((award) => award.reactionid);
  if (!reactionids.length) {
    els.awardConfirmError.textContent = "请至少选择一个社区奖励。";
    return;
  }

  clearMessage();
  state.awardsBusy = true;
  els.awardConfirmError.textContent = "";
  els.awardModalError.textContent = "";
  updateAwardOrderButton();
  setButtonBusy(els.awardSubmitBtn, true, "赠送中…");

  try {
    const order = await request("/steam/awards/orders", {
      method: "POST",
      token: state.token,
      body: {
        provider_steam_id: state.awardProviderId,
        reactionids,
      },
    });
    replaceAwardOrder(order);
    renderAwardSuccess(order);
    if (order.status === "delivered") {
      showMessage("社区奖励已全部赠送，可重新查询剩余奖励。", "success");
    } else if (order.status === "pending_payment") {
      showMessage("奖励订单已创建，请完成支付。", "success");
    } else {
      showMessage("订单已创建，但交付未完全成功，可在订单中重试。", "info");
    }
    await loadAwardsOffer({ silent: true });
    await loadAwardOrders({ silent: true });
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    els.awardConfirmError.textContent = error.message;
    els.awardModalError.textContent = error.message;
    showMessage(error.message, "error");
    await loadAwardOrders({ silent: true });
  } finally {
    state.awardsBusy = false;
    setButtonBusy(els.awardSubmitBtn, false);
    updateAwardOrderButton();
  }
}

async function loadAwardOrders({ silent = false } = {}) {
  if (!state.token) {
    return;
  }

  try {
    const orders = await request("/steam/awards/orders", { token: state.token });
    state.awardOrders = Array.isArray(orders) ? orders : [];
    state.awardOrdersLoaded = true;
    renderAwardOrders();
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    els.awardOrdersStatus.textContent = error.message;
    if (!silent) {
      showMessage(error.message, "error");
    }
  }
}

function awardOrderActionError(error) {
  if (error.status === 401) {
    clearSession();
    render();
    showMessage("登录状态已失效，请重新登录。", "error");
    return true;
  }
  return false;
}

async function onPayAwardOrder(order, button) {
  clearMessage();
  setButtonBusy(button, true, "支付中…");
  try {
    const updated = await request(`/steam/awards/orders/${order.id}/pay`, {
      method: "POST",
      token: state.token,
    });
    replaceAwardOrder(updated);
    showMessage(
      updated.status === "delivered"
        ? "支付成功，社区奖励已全部赠送。"
        : "支付成功，交付尚未完全成功，可在订单中重试。",
      updated.status === "delivered" ? "success" : "info",
    );
    await loadAwardsOffer({ silent: true });
    await loadAwardOrders({ silent: true });
  } catch (error) {
    if (awardOrderActionError(error)) {
      return;
    }
    showMessage(error.message, "error");
    await loadAwardOrders({ silent: true });
  } finally {
    setButtonBusy(button, false);
  }
}

async function onCancelAwardOrder(order, button) {
  clearMessage();
  setButtonBusy(button, true, "取消中…");
  try {
    const updated = await request(`/steam/awards/orders/${order.id}/cancel`, {
      method: "POST",
      token: state.token,
    });
    replaceAwardOrder(updated);
    showMessage("奖励订单已取消，占用的点数已释放。", "success");
    await loadAwardsOffer({ silent: true });
    await loadAwardOrders({ silent: true });
  } catch (error) {
    if (awardOrderActionError(error)) {
      return;
    }
    showMessage(error.message, "error");
    await loadAwardOrders({ silent: true });
  } finally {
    setButtonBusy(button, false);
  }
}

async function onRetryAwardOrder(order, button) {
  clearMessage();
  setButtonBusy(button, true, "交付中…");
  try {
    const updated = await request(`/steam/awards/orders/${order.id}/retry`, {
      method: "POST",
      token: state.token,
    });
    replaceAwardOrder(updated);
    showMessage(
      updated.status === "delivered"
        ? "社区奖励已全部赠送。"
        : "已重试交付，仍有未成功的奖励，可稍后再次重试。",
      updated.status === "delivered" ? "success" : "info",
    );
    await loadAwardsOffer({ silent: true });
    await loadAwardOrders({ silent: true });
  } catch (error) {
    if (awardOrderActionError(error)) {
      return;
    }
    showMessage(error.message, "error");
    await loadAwardOrders({ silent: true });
  } finally {
    setButtonBusy(button, false);
  }
}

// --- 社区奖励定价管理（X-Admin-Token，token 只存 sessionStorage） ---

function currentAdminToken() {
  return (
    els.awardsAdminToken.value.trim()
    || sessionStorage.getItem(ADMIN_TOKEN_STORAGE_KEY)
    || ""
  );
}

function applyAdminPricing(pricing) {
  state.adminPricing = pricing;
  els.awardsFreeMode.checked = Boolean(pricing.free_mode);
  els.awardsPrice.value = String(pricing.price_cents_per_1000_points);
  els.awardsAdminStatus.textContent =
    `当前定价：${pricing.free_mode ? "免费" : "收费"} · 每 1000 点 ${pricing.price_cents_per_1000_points} 分 · ${pricing.currency}`;
}

async function loadAwardPricingFromAdmin() {
  const adminToken = currentAdminToken();
  if (!adminToken) {
    els.awardsAdminStatus.textContent = "请先填写管理 token。";
    showMessage("请先填写管理 token。", "error");
    return;
  }

  setButtonBusy(els.awardsAdminLoadBtn, true, "读取中…");
  try {
    const pricing = await request("/admin/awards/pricing", {
      headers: { "X-Admin-Token": adminToken },
    });
    sessionStorage.setItem(ADMIN_TOKEN_STORAGE_KEY, adminToken);
    applyAdminPricing(pricing);
    showMessage("已读取社区奖励定价。", "success");
  } catch (error) {
    els.awardsAdminStatus.textContent = error.message;
    showMessage(error.message, "error");
  } finally {
    setButtonBusy(els.awardsAdminLoadBtn, false);
  }
}

async function saveAwardPricing() {
  const adminToken = currentAdminToken();
  if (!adminToken) {
    els.awardsAdminStatus.textContent = "请先填写管理 token。";
    showMessage("请先填写管理 token。", "error");
    return;
  }

  const priceValue = Number(els.awardsPrice.value);
  if (!Number.isInteger(priceValue) || priceValue < 0) {
    els.awardsAdminStatus.textContent = "每 1000 点价格必须是非负整数（单位：分）。";
    showMessage("每 1000 点价格必须是非负整数（单位：分）。", "error");
    return;
  }

  setButtonBusy(els.awardsAdminSaveBtn, true, "保存中…");
  try {
    const pricing = await request("/admin/awards/pricing", {
      method: "PUT",
      headers: { "X-Admin-Token": adminToken },
      body: {
        free_mode: els.awardsFreeMode.checked,
        price_cents_per_1000_points: priceValue,
        currency: "CNY",
      },
    });
    sessionStorage.setItem(ADMIN_TOKEN_STORAGE_KEY, adminToken);
    applyAdminPricing(pricing);
    showMessage("社区奖励定价已保存，改价只影响新订单。", "success");
  } catch (error) {
    els.awardsAdminStatus.textContent = error.message;
    showMessage(error.message, "error");
  } finally {
    setButtonBusy(els.awardsAdminSaveBtn, false);
  }
}

function setGameButtonsBusy(busy) {
  for (const button of [els.gameSearchBtn, els.gameFeaturedBtn, els.gameCatalogBtn]) {
    button.disabled = busy;
  }
}

async function loadGames({ mode = state.gamesMode, query = "", page = 1, silent = false } = {}) {
  if (!state.token || !state.steamAccount) {
    return;
  }

  // 功能关闭时服务端会返回 403；前端直接短路，避免无意义请求与错误提示。
  if (!featureEnabled("game_shop")) {
    renderShop();
    return;
  }

  if (!silent) {
    clearMessage();
  }
  setGameButtonsBusy(true);
  els.shopStatus.textContent = mode === "catalog"
    ? "正在加载 Steam 游戏大全…"
    : mode === "search"
      ? "正在搜索 Steam 商店…"
      : "正在加载 Steam 推荐游戏…";

  try {
    let data;
    if (mode === "featured") {
      data = await request("/steam/games/featured", { token: state.token });
    } else {
      const params = new URLSearchParams({
        query: mode === "search" ? query : "",
        page: String(page),
        page_size: String(GAME_PAGE_SIZE),
      });
      data = await request(`/steam/games?${params.toString()}`, { token: state.token });
    }

    state.games = Array.isArray(data.games) ? data.games : [];
    state.gamesLoaded = true;
    state.gamesMode = mode;
    state.gamesQuery = mode === "search" ? query : "";
    state.gamesSource = data.source || (mode === "featured" ? "steam" : "catalog");
    state.gamesPage = Number(data.page) || page || 1;
    state.gamesPageSize = Number(data.page_size) || GAME_PAGE_SIZE;
    state.gamesTotal = Number.isFinite(data.total) ? data.total : state.games.length;
    renderShop();

    if (!silent) {
      showMessage(`${describeGamesMode()}：共 ${state.gamesTotal} 个结果。`, "success");
    }
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    els.shopStatus.textContent = error.message;
    if (!silent) {
      showMessage(error.message, "error");
    }
  } finally {
    setGameButtonsBusy(false);
  }
}

async function loadOrders({ silent = false } = {}) {
  if (!state.token) {
    return;
  }

  try {
    const orders = await request("/steam/orders", { token: state.token });
    state.orders = Array.isArray(orders) ? orders : [];
    state.ordersLoaded = true;
    renderOrders();
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    els.ordersStatus.textContent = error.message;
    if (!silent) {
      showMessage(error.message, "error");
    }
  }
}

async function loadGiftEligibility({ refresh = false, silent = true } = {}) {
  if (!state.token || !state.steamAccount) {
    state.giftEligibility = null;
    state.giftEligibilityLoaded = false;
    renderGiftEligibility();
    return;
  }

  if (!silent) {
    clearMessage();
  }

  try {
    const data = await request(
      `/steam/gift-eligibility?refresh=${refresh ? "true" : "false"}`,
      { token: state.token },
    );
    state.giftEligibility = data || null;
    state.giftEligibilityLoaded = true;
    renderGiftEligibility();
    renderShop();
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    state.giftEligibility = null;
    state.giftEligibilityLoaded = true;
    renderGiftEligibility();
    renderShop();
    if (!silent) {
      showMessage(error.message, "error");
    }
  }
}

async function onBuyGame(game, button) {
  clearMessage();
  setButtonBusy(button, true, "下单中…");

  try {
    const order = await request("/steam/orders", {
      method: "POST",
      token: state.token,
      body: {
        app_id: game.app_id,
        message: els.orderMessage.value.trim(),
      },
    });
    replaceOrder(order);
    if (game.available_gifts > 0) {
      game.available_gifts -= 1;
    }
    renderShop();
    els.orderMessage.value = "";
    showMessage(`已锁定一份「${order.game_name}」礼物，请完成支付。`, "success");
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    showMessage(error.message, "error");
    // 下单失败可能因为库存或好友资格变化，重新加载订单、资格与游戏库存以便核对。
    await loadOrders({ silent: true });
    await loadGiftEligibility({ silent: true });
    await loadGames({ mode: state.gamesMode, query: state.gamesQuery, page: state.gamesPage, silent: true });
  } finally {
    setButtonBusy(button, false);
  }
}

async function onPayOrder(order, button) {
  clearMessage();
  setButtonBusy(button, true, "支付中…");

  try {
    const updated = await request(`/steam/orders/${order.id}/pay`, {
      method: "POST",
      token: state.token,
    });
    replaceOrder(updated);
    if (updated.status === "gifted") {
      showMessage(`支付成功，服务账号已赠送「${updated.game_name}」。`, "success");
    } else {
      showMessage("支付成功，赠送尚未完成，可稍后重试赠送。", "info");
    }
    await loadGames({
      mode: state.gamesMode,
      query: state.gamesQuery,
      page: state.gamesPage,
      silent: true,
    });
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    showMessage(error.message, "error");
    // 支付状态可能已经落库，重新读取订单确认；好友资格也可能影响赠送结果。
    await loadOrders({ silent: true });
    await loadGiftEligibility({ silent: true });
  } finally {
    setButtonBusy(button, false);
  }
}

async function onCancelOrder(order, button) {
  clearMessage();
  setButtonBusy(button, true, "取消中…");

  try {
    const updated = await request(`/steam/orders/${order.id}/cancel`, {
      method: "POST",
      token: state.token,
    });
    replaceOrder(updated);
    showMessage("订单已取消，锁定的礼物已释放。", "success");
    await loadGames({ mode: state.gamesMode, query: state.gamesQuery, page: state.gamesPage, silent: true });
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    showMessage(error.message, "error");
    await loadOrders({ silent: true });
  } finally {
    setButtonBusy(button, false);
  }
}

async function onRetryOrder(order, button) {
  clearMessage();
  setButtonBusy(button, true, "赠送中…");

  try {
    const updated = await request(`/steam/orders/${order.id}/gift`, {
      method: "POST",
      token: state.token,
    });
    replaceOrder(updated);
    showMessage(`服务账号已赠送「${updated.game_name}」。`, "success");
    await loadGames({
      mode: state.gamesMode,
      query: state.gamesQuery,
      page: state.gamesPage,
      silent: true,
    });
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
      return;
    }
    showMessage(error.message, "error");
    await loadOrders({ silent: true });
    await loadGiftEligibility({ silent: true });
  } finally {
    setButtonBusy(button, false);
  }
}

async function onGameSearch(event) {
  event.preventDefault();
  const term = els.gameQuery.value.trim();
  await loadGames({
    mode: term ? "search" : "catalog",
    query: term,
    page: 1,
  });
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
  state.games = [];
  state.gamesLoaded = false;
  state.gamesMode = "featured";
  state.gamesSource = "steam";
  state.gamesPage = 1;
  state.gamesPageSize = GAME_PAGE_SIZE;
  state.gamesTotal = 0;
  state.gamesQuery = "";
  state.orders = [];
  state.ordersLoaded = false;
  state.giftEligibility = null;
  state.giftEligibilityLoaded = false;
  state.awardsOffer = null;
  state.awardsOfferLoaded = false;
  state.awardSelected = new Set();
  state.awardProviderId = null;
  state.awardOrders = [];
  state.awardOrdersLoaded = false;
  state.awardsBusy = false;
  els.steamInput.value = "";
  els.serviceFriendsList.replaceChildren();
  els.friendsList.replaceChildren();
  els.friendOptions.replaceChildren();
  els.giftOptions.replaceChildren();
  els.giftsList.replaceChildren();
  els.gameList.replaceChildren();
  els.ordersList.replaceChildren();
  els.awardCardGrid.replaceChildren();
  els.awardProviderList.replaceChildren();
  els.awardOrdersList.replaceChildren();
  closeAwardModal();
  state.awardStep = "select";
  els.awardsOffer.classList.add("hidden");
  els.gamePager.classList.add("hidden");
  els.ordersStatus.textContent = "我的订单：尚未加载。";
  els.awardsStatus.textContent =
    "查询当前绑定账号仍可获得的个人资料奖励，由服务账号赠送到该账号。";
  els.awardOrdersStatus.textContent = "我的奖励订单：尚未加载。";
  els.shopStatus.textContent = "搜索 Steam 游戏或浏览游戏大全，支付后由服务账号赠送。";
  els.giftForm.reset();
  els.gameSearchForm.reset();
  closeSteamPreview();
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
      state.giftEligibility = null;
      state.giftEligibilityLoaded = false;
      state.awardsOffer = null;
      state.awardsOfferLoaded = false;
      state.awardSelected = new Set();
      state.awardProviderId = null;
    }
    renderSteam();

    if (state.steamAccount) {
      // 页面加载时只读本地缓存，避免无谓地调用 Steam 接口；用户可手动刷新。
      await Promise.all([
        loadFriends({ refresh: false, silent: true }),
        loadGifts({ silent: true }),
        loadFriendRequest({ silent: true }),
        loadGiftEligibility({ silent: true }),
        loadOrders({ silent: true }),
        loadGames({ mode: "featured", silent: true }),
        loadAwardOrders({ silent: true }),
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
    if (state.steamAccount) {
      // 好友缓存刚刷新过，顺带更新当前账号的赠送资格。
      void loadGiftEligibility({ silent: true });
    }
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
    await loadGiftEligibility({ refresh: true, silent: true });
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

function isHttpUrl(value) {
  return typeof value === "string" && /^https?:\/\//i.test(value);
}

function closeSteamPreview() {
  state.steamPreview = null;
  els.steamPreviewModal.classList.add("hidden");
  els.steamPreviewError.textContent = "";
}

function dismissSteamPreview() {
  // 绑定请求进行中时忽略取消/关闭：请求已经发出，用户此时关闭会产生误导。
  if (els.steamPreviewConfirm.disabled) {
    return;
  }
  closeSteamPreview();
}

function openSteamPreview(preview) {
  state.steamPreview = preview;
  els.steamPreviewError.textContent = "";

  const name = preview.personaname || preview.steam_id;
  // 昵称来自 Steam 用户，属于不可信输入：只通过 textContent 写入。
  els.steamPreviewName.textContent = name;
  els.steamPreviewId.textContent = `SteamID64：${preview.steam_id}`;

  els.steamPreviewAvatar.replaceChildren();
  if (isHttpUrl(preview.avatar_url)) {
    const image = document.createElement("img");
    image.src = preview.avatar_url.replace(/^http:/, "https:");
    image.alt = "";
    els.steamPreviewAvatar.appendChild(image);
  } else {
    // 头像缺失时用昵称或 SteamID 首字母占位，不阻断确认。
    els.steamPreviewAvatar.textContent = name.slice(0, 1).toUpperCase();
  }

  if (isHttpUrl(preview.profile_url)) {
    els.steamPreviewLink.href = preview.profile_url;
  } else {
    els.steamPreviewLink.removeAttribute("href");
  }

  els.steamPreviewModal.classList.remove("hidden");
  els.steamPreviewConfirm.focus();
}

async function onBindSteam(event) {
  event.preventDefault();
  clearMessage();

  const steamId = els.steamInput.value.trim();
  if (!steamId) {
    showMessage("请输入 SteamID64 或个人资料链接。", "error");
    return;
  }

  // 第一步只做只读预览；拿到 Steam 昵称与头像后由用户确认，确认前不写库。
  setFormBusy(els.steamForm, true, "查询中…");
  try {
    const preview = await request(
      `/steam/binding/preview?steam_id=${encodeURIComponent(steamId)}`,
      { token: state.token },
    );
    openSteamPreview(preview);
  } catch (error) {
    if (error.status === 401) {
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
    } else {
      // 400/404/409/5xx 都不弹窗、不写库，可直接修改输入后重试。
      showMessage(error.message, "error");
    }
  } finally {
    setFormBusy(els.steamForm, false);
  }
}

async function onConfirmSteamBinding() {
  const preview = state.steamPreview;
  if (!preview) {
    closeSteamPreview();
    return;
  }

  clearMessage();
  els.steamPreviewError.textContent = "";
  setButtonBusy(els.steamPreviewConfirm, true, "绑定中…");
  els.steamPreviewCancel.disabled = true;
  els.steamPreviewClose.disabled = true;

  try {
    const account = await request("/steam/binding", {
      method: "POST",
      token: state.token,
      // 提交预览返回的归一化 SteamID64，保证展示与写库的是同一个账号。
      body: { steam_id: preview.steam_id },
    });
    state.steamAccount = account;
    state.steamLoaded = true;
    state.friendRequest = null;
    state.friendRequestLoaded = false;
    state.giftEligibility = null;
    state.giftEligibilityLoaded = false;
    els.steamInput.value = "";
    closeSteamPreview();
    renderSteam();
    showMessage("Steam 账号绑定成功。", "success");
    // 好友同步可能较慢，不阻塞绑定按钮恢复。
    void loadFriends({ refresh: true, silent: true });
    void loadGifts({ silent: true });
    void loadOrders({ silent: true });
    void loadGames({ mode: "featured", silent: true });
    void loadGiftEligibility({ silent: true });
    void loadAwardOrders({ silent: true });
    // 服务端的自动好友请求在响应后异步执行，稍后再读一次状态。
    void loadFriendRequest({ silent: true });
    setTimeout(() => {
      if (state.steamAccount) {
        void loadFriendRequest({ silent: true });
        void loadGiftEligibility({ silent: true });
      }
    }, 2000);
  } catch (error) {
    if (error.status === 401) {
      closeSteamPreview();
      clearSession();
      render();
      showMessage("登录状态已失效，请重新登录。", "error");
    } else if (error.status === 409) {
      // 预览与确认之间绑定状态可能已变化：关闭弹窗并刷新真实绑定状态。
      closeSteamPreview();
      showMessage(error.message, "error");
      await loadSteamBinding();
    } else {
      // 其它失败留在弹窗内提示，用户可取消后修改输入或重试。
      els.steamPreviewError.textContent = error.message;
    }
  } finally {
    setButtonBusy(els.steamPreviewConfirm, false);
    els.steamPreviewCancel.disabled = false;
    els.steamPreviewClose.disabled = false;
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
    state.games = [];
    state.gamesLoaded = false;
    state.gamesMode = "featured";
    state.gamesQuery = "";
    state.gamesPage = 1;
    state.gamesTotal = 0;
    state.orders = [];
    state.ordersLoaded = false;
    state.giftEligibility = null;
    state.giftEligibilityLoaded = false;
    state.awardsOffer = null;
    state.awardsOfferLoaded = false;
    state.awardSelected = new Set();
    state.awardProviderId = null;
    state.awardOrders = [];
    state.awardOrdersLoaded = false;
    els.friendOptions.replaceChildren();
    els.giftOptions.replaceChildren();
    els.giftForm.reset();
    els.gameList.replaceChildren();
    els.ordersList.replaceChildren();
    els.awardCardGrid.replaceChildren();
    els.awardProviderList.replaceChildren();
    els.awardOrdersList.replaceChildren();
    closeAwardModal();
    state.awardStep = "select";
    els.awardsOffer.classList.add("hidden");
    els.gamePager.classList.add("hidden");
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
  els.steamPreviewCancel.addEventListener("click", dismissSteamPreview);
  els.steamPreviewClose.addEventListener("click", dismissSteamPreview);
  els.steamPreviewConfirm.addEventListener("click", onConfirmSteamBinding);
  // 点击遮罩只关闭弹窗；点击卡片内部不触发。
  els.steamPreviewModal.addEventListener("click", (event) => {
    if (event.target === els.steamPreviewModal) {
      dismissSteamPreview();
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !els.steamPreviewModal.classList.contains("hidden")) {
      dismissSteamPreview();
    }
  });
  els.friendRequestBtn.addEventListener("click", onRequestFriend);
  els.friendRequestRefreshBtn.addEventListener("click", onRefreshFriendRequest);
  els.friendRequestCancelBtn.addEventListener("click", onCancelFriendRequest);
  els.serviceFriendsLoadBtn.addEventListener("click", loadServiceFriends);
  els.friendsRefreshBtn.addEventListener("click", () => loadFriends({ refresh: true }));
  els.giftInventoryBtn.addEventListener("click", loadGiftInventory);
  els.giftForm.addEventListener("submit", onSendGift);
  els.gameSearchForm.addEventListener("submit", onGameSearch);
  els.gameFeaturedBtn.addEventListener("click", () => {
    void loadGames({ mode: "featured" });
  });
  els.gameCatalogBtn.addEventListener("click", () => {
    els.gameQuery.value = "";
    void loadGames({ mode: "catalog", query: "", page: 1 });
  });
  els.gamePrevBtn.addEventListener("click", () => {
    if (state.gamesPage > 1) {
      void loadGames({
        mode: state.gamesMode,
        query: state.gamesQuery,
        page: state.gamesPage - 1,
      });
    }
  });
  els.gameNextBtn.addEventListener("click", () => {
    void loadGames({
      mode: state.gamesMode,
      query: state.gamesQuery,
      page: state.gamesPage + 1,
    });
  });
  els.awardsRefreshBtn.addEventListener("click", () => loadAwardsOffer());
  els.awardModalClose.addEventListener("click", closeAwardModal);
  els.awardModal.addEventListener("click", (event) => {
    // 原生 dialog 的 ::backdrop 点击事件以 dialog 本身为目标。
    if (event.target === els.awardModal) {
      closeAwardModal();
    }
  });
  els.awardModal.addEventListener("cancel", (event) => {
    event.preventDefault();
    closeAwardModal();
  });
  els.awardsOrderBtn.addEventListener("click", openAwardConfirm);
  els.awardSubmitBtn.addEventListener("click", onCreateAwardOrder);
  els.awardConfirmBack.addEventListener("click", () => {
    showAwardStep("select");
  });
  els.awardSuccessClose.addEventListener("click", closeAwardModal);
  els.awardsAdminLoadBtn.addEventListener("click", loadAwardPricingFromAdmin);
  els.awardsAdminSaveBtn.addEventListener("click", saveAwardPricing);
  els.logoutBtn.addEventListener("click", onLogout);
}

async function init() {
  bindEvents();
  // 功能开关决定是否渲染付费售卖界面，必须在首次渲染前读取。
  await loadFeatures();
  render();

  if (state.token) {
    await loadCurrentUser();
  } else {
    setActiveTab("login");
  }
}

init();


// ===== 页面视图路由：服务 / 社区荣誉 / 游戏 / 好友 / 账号 各自成页 =====
const VIEW_NAMES = ["hub", "awards", "shop", "friends", "account"];

function currentViewName() {
  const raw = (window.location.hash || "").replace(/^#\/?/, "").trim();
  return VIEW_NAMES.includes(raw) ? raw : "hub";
}

function applyView() {
  const name = currentViewName();
  for (const el of document.querySelectorAll("#user-view .view")) {
    el.classList.toggle("is-active", el.dataset.view === name);
  }
  for (const link of document.querySelectorAll(".nav-link[data-nav]")) {
    link.classList.toggle("is-active", link.dataset.nav === name);
  }
  const heading = document.querySelector(
    '.view[data-view="' + name + '"] .view-head h2',
  );
  document.title = "SteamNest · " + (heading ? heading.textContent : "账号中心");
  window.scrollTo(0, 0);
}

window.addEventListener("hashchange", applyView);
applyView();
