// 社交管理页面入口：导航、群聊与私聊列表、bot管理、默认配置、能力表、全局设置

import { renderBilling } from "./billing.js?v=1.0.10-7";
import { broadcastView } from "./broadcast.js?v=1.0.10-7";
import { sandboxSettings } from "./cua.js?v=1.0.10-7";
import { Editor } from "./editor.js?v=1.0.10-7";
import { LOGOS } from "./logos.js?v=1.0.10-7";
import { statsSettings } from "./stats.js?v=1.0.10-7";
import { busy, button, confirm, dialog, empty, failed, h, icon, loading, number, row, select, tags, toast, toggle } from "./ui.js?v=1.0.10-7";

const bridge = window.AstrBotPluginView;
const $ = (id) => document.getElementById(id);

const VIEWS = {
  groups: { label: "群聊管理", icon: "groups", desc: "每个群的设置、发言统计和分析报告；设置可以跟随平台默认，也可以单独修改" },
  chats: { label: "私聊管理", icon: "chat", desc: "每个私聊可以跟随平台默认，也可以单独设置" },
  bots: { label: "bot管理", icon: "bot", desc: "机器人自己的资料、每个人格对应的昵称和头像、QQ 空间说说，以及待处理的申请" },
  defaults: { label: "默认配置", icon: "sliders", desc: "没有单独设置的群和私聊都使用这里的配置，每个平台各有一份" },
  billing: { label: "价格管理", icon: "wallet", desc: "模型价格、沙盒价格、卡密、余额和消费记录；哪些会话收费在「默认配置」或单个群、私聊的「收费」里设置" },
  caps: { label: "平台能力", icon: "grid", desc: "各平台接口开放的功能不同，不可用的指令和设置会自动隐藏" },
  settings: { label: "全局设置", icon: "cog", desc: "对所有平台、群和私聊生效" },
};

const state = {
  view: "groups",
  meta: null,
  platform: "",
  // 群聊和私聊页面的列表、选中的条目、筛选和搜索
  items: [],
  listed: true,
  current: "",
  filter: "all",
  query: "",
  // 默认配置页正在看哪一类
  scope: "group",
};

// 每次切换平台或群都递增，过期请求的结果直接丢弃
let ticket = 0;
let editor = null;
// 当前页面没保存的内容的名字，没有则为空
let unsaved = () => "";

// 只读取内容的接口，断线时可以放心重试
const READS = new Set(["bootstrap", "groups", "group", "chats", "chat", "account", "bots", "bot", "image", "stats/speech", "stats/chat", "stats/reports", "stats/report", "stats/job", "broadcast", "feed", "feed/detail", "feed/visitors", "feed/times", "billing/models", "billing/cards", "billing/accounts", "billing/log", "billing/usage", "cua", "cua/sessions", "cua/screen", "cua/files", "cua/storage", "cua/events", "cua/bills"]);
const RETRY_AFTER = [300, 1200];
const BROKEN = /status code (502|503|504)\b|network error/i;

/** AstrBot 会关掉空闲几秒的连接，中间的代理如果还在用旧连接转发，就会返回 502；重试时会换新连接。 */
async function request(path, send) {
  for (let count = 0; ; count += 1) {
    try {
      return await send();
    } catch (error) {
      const broken = String(error?.message).match(BROKEN);
      if (!broken) throw error;
      const code = broken[1] ? `（${broken[1]}）` : "";
      if (!READS.has(path)) throw new Error(`连接中断${code}，这次操作不一定成功，请刷新后确认`);
      if (count >= RETRY_AFTER.length) throw new Error(`连不上 AstrBot${code}，请稍后刷新`);
      await new Promise((resolve) => setTimeout(resolve, RETRY_AFTER[count]));
    }
  }
}

const api = (path, body = {}) => request(path, () => bridge.apiPost(path, body));
const upload = (path, file) => bridge.upload(path, file);
const download = (path, params, name) => bridge.download(path, params, name);
const bootstrap = () => request("bootstrap", () => bridge.apiGet("bootstrap"));
const platform = () => state.meta.platforms.find((p) => p.id === state.platform);

function logo(name, size = 22) {
  return LOGOS[name]
    ? h("img", { class: "logo", src: LOGOS[name], alt: "", width: String(size), height: String(size) })
    : h("span", { class: "logo fallback", style: `width:${size}px;height:${size}px` }, icon("groups", size - 6));
}

// ---------- 框架 ----------

async function canLeave() {
  if (editor && !(await editor.canLeave())) return false;
  if (unsaved()) return confirm("放弃未保存的修改？", `${unsaved()}还没有保存，离开后会丢失。`, "放弃修改", true);
  return true;
}

async function go(view) {
  if (view === state.view || !(await canLeave())) return;
  Object.assign(state, { view, current: "", items: [], filter: "all", query: "" });
  render();
}

function renderNav() {
  $("nav").replaceChildren(
    ...Object.entries(VIEWS).map(([key, view]) =>
      h(
        "button",
        { type: "button", class: key === state.view ? "active" : "", "aria-current": key === state.view ? "page" : undefined, onclick: () => go(key) },
        icon(view.icon),
        h("span", {}, view.label),
      ),
    ),
  );
}

function render() {
  ticket += 1;
  editor = null;
  unsaved = () => "";
  renderNav();
  const view = VIEWS[state.view];
  $("page-title").textContent = view.label;
  $("page-desc").textContent = view.desc;
  $("page-actions").replaceChildren();
  $("view").replaceChildren();
  ({ groups: () => renderBench(groupBench()), chats: () => renderBench(chatBench()), bots: () => renderBench(botBench()), defaults: renderDefaults, billing: renderMoney, caps: renderCaps, settings: renderSettings })[state.view]();
}

function makeEditor(root, kind, onsaved) {
  return new Editor(root, { api, upload, download, meta: state.meta, onsaved, kind });
}

function platformBar(onchange) {
  const bar = h("div", { class: "platform-bar", role: "tablist", "aria-label": "选择平台" });
  const list = state.meta.platforms;
  bar.append(
    ...list.map((p) => {
      const active = p.id === state.platform;
      return h(
        "button",
        {
          type: "button",
          role: "tab",
          "aria-selected": String(active),
          class: `platform-pill${active ? " active" : ""}`,
          title: `${p.label}（${p.id}）${p.online ? "" : "，没有运行"}`,
          onclick: async () => {
            if (p.id === state.platform || !(await canLeave())) return;
            state.platform = p.id;
            state.current = "";
            bar.replaceWith(platformBar(onchange));
            onchange();
          },
        },
        logo(p.name, 20),
        h("span", {}, p.id === p.name || !p.name ? (p.name ? p.label : p.id) : p.id),
        h("i", { class: `status${p.online ? " on" : ""}` }),
      );
    }),
  );
  return bar;
}

function noPlatform() {
  $("view").replaceChildren(h("section", { class: "card" }, empty("还没有启用任何消息平台，请先在 AstrBot 的「机器人」页面添加")));
}

// ---------- 群聊与私聊共用的列表和详情 ----------

const matches = (item, query) => !query || item.name.toLowerCase().includes(query) || item.id.toLowerCase().includes(query);

/**
 * 左边列表、右边设置。spec 描述群聊和私聊不同的部分：
 *   kind 设置的种类；noun 称呼；key 接口里的编号字段；list / detail 接口，list 也是列表在返回结果里的名字
 *   metrics(items) 顶部数字，每项是 [名称, 数字, 单位, 补充说明]；filters(items) 筛选；sub(item) 列表小字；marks(item) 列表图标；faded(item) 是否变淡
 *   compact 为 true 时是没有搜索和数字的窄列表，打开页面就选中第一项
 *   extra 右上角多一个按钮，打开和具体条目无关的内容；bulk 某个筛选下多一个按钮，处理筛选出来的所有条目
 *   about(item) 详情小字；actions(item, tools) 详情按钮；note(result) 详情上方的提示
 */
function renderBench(spec) {
  if (!state.meta.platforms.length) return noPlatform();
  const metrics = h("div", { class: "metrics" });
  const list = h("div", { class: "group-list" });
  const search = h("input", {
    type: "search",
    placeholder: spec.search,
    "aria-label": spec.search,
    oninput: () => {
      state.query = search.value;
      drawList();
    },
  });
  search.value = state.query;
  const filters = h("div", { class: "filters" });
  const note = h("p", { class: "muted list-note" });
  // 处理筛选出来的所有条目，做完重新加载
  const bulk = spec.bulk
    ? button(spec.bulk.label, {
        iconName: "trash",
        small: true,
        kind: "text-danger",
        onclick: async (event) => {
          if ((await canLeave()) && (await spec.bulk.run(event.target.closest("button")))) await load(true);
        },
      })
    : h("span", {});
  const detail = h("div", { class: "detail" });
  const bench = h(
    "div",
    { class: `workbench${spec.compact ? " narrow" : ""}` },
    h("aside", { class: `card list-panel${spec.compact ? " panel-nav" : ""}` }, !spec.compact && h("div", { class: "list-head" }, h("label", { class: "search" }, icon("search", 16), search), filters, bulk), note, list),
    detail,
  );
  // 重画当前详情的标题和按钮，不动正在编辑的内容
  let drawHead = () => {};
  $("view").append(platformBar(load), ...(spec.compact ? [] : [metrics]), bench);
  const EXTRA = "*extra";
  const extra = spec.extra && button(spec.extra.label, { iconName: spec.extra.icon, onclick: () => openExtra() });
  $("page-actions").append(
    ...(extra ? [extra] : []),
    button("刷新", {
      iconName: "refresh",
      onclick: async (event) => {
        if (await canLeave()) await busy(event.target.closest("button"), () => load(true));
      },
    }),
  );

  function drawAll() {
    metrics.replaceChildren(...spec.metrics(state.items).map(([label, value, unit, more]) => h("div", { class: "metric" }, h("span", {}, label), h("strong", {}, value, h("em", {}, unit)), more && h("small", {}, more))));
    drawList();
  }

  function drawList() {
    const options = spec.filters(state.items).filter(Boolean);
    if (!options.some(([key]) => key === state.filter)) state.filter = "all";
    filters.replaceChildren(
      ...options.map(([key, label]) =>
        h(
          "button",
          {
            type: "button",
            class: `filter${state.filter === key ? " active" : ""}`,
            "aria-pressed": String(state.filter === key),
            onclick: () => {
              state.filter = key;
              drawList();
            },
          },
          label,
        ),
      ),
    );
    note.textContent = spec.unlisted;
    note.hidden = state.listed;
    bulk.hidden = state.filter !== spec.bulk?.filter;
    const query = state.query.trim().toLowerCase();
    const picked = options.find(([key]) => key === state.filter)[2];
    const rows = state.items.filter((item) => picked(item) && matches(item, query));
    list.replaceChildren(
      ...(rows.length
        ? rows.map((item) =>
            h(
              "button",
              { type: "button", class: `group-item${item.id === state.current ? " active" : ""}${spec.faded(item) ? " left" : ""}`, onclick: () => open(item.id) },
              avatar(item),
              h(
                "span",
                { class: "group-copy" },
                h("span", { class: "group-name" }, item.name || item.id),
                h("span", { class: "group-sub" }, [item.name && !item.device && item.id, ...spec.sub(item)].filter(Boolean).join(" · ")),
              ),
              spec.marks(item),
              item.own.length ? h("span", { class: "mark", title: `单独设置了：${item.own.map((s) => state.meta.sections[s]).join("、")}` }, icon("sliders", 15)) : null,
            ),
          )
        : [empty(state.items.length ? `没有符合条件的${spec.noun}` : typeof spec.none === "function" ? spec.none() : spec.none)]),
    );
  }

  // 广播占用右边的位置，不属于列表里的任何一项
  async function openExtra() {
    if (state.current === EXTRA || !(await canLeave())) return;
    ticket += 1;
    state.current = EXTRA;
    drawList();
    drawDetail();
    frame(h("span", { class: "avatar device", style: "width:44px;height:44px" }, icon(spec.extra.icon, 24)), h("div", { class: "detail-copy" }, h("h3", {}, spec.extra.label), h("p", {}, spec.extra.about())), ...spec.extra.view());
  }

  function drawDetail() {
    bench.classList.toggle("opened", Boolean(state.current));
    if (state.current) return;
    editor = null;
    detail.replaceChildren(h("section", { class: "card" }, empty(`从左边选择一个${spec.noun}开始设置`)));
  }

  async function load(keep = false, tab = keep === true ? editor?.tab : undefined) {
    ticket += 1;
    const mine = ticket;
    const before = keep === true ? state.current : "";
    state.current = "";
    state.items = [];
    if (extra) extra.disabled = true;
    metrics.replaceChildren();
    if (spec.compact) bench.replaceChildren(h("section", { class: "card bench-empty" }, loading()));
    else list.replaceChildren(loading());
    note.hidden = true;
    drawDetail();
    try {
      if (keep === true) {
        const meta = await bootstrap();
        // 等待期间可能已经切到别的页面，不能去动那个页面的平台栏
        if (mine !== ticket) return undefined;
        state.meta = meta;
      }
      if (!platform()) {
        state.platform = state.meta.platforms[0]?.id ?? "";
        return render();
      }
      if (keep === true) document.querySelector(".platform-bar").replaceWith(platformBar(load));
      const result = await api(spec.list, { platform_id: state.platform });
      if (mine !== ticket) return undefined;
      state.items = result[spec.list];
      state.listed = result.listed;
      // 一项都没有时不分左右两栏
      if (spec.compact) bench.replaceChildren(...(state.items.length ? [list.parentElement, detail] : [h("section", { class: "card bench-empty" }, empty(spec.none()))]));
      if (extra) extra.disabled = false;
      drawAll();
      if (before === EXTRA) await openExtra();
      else if (before && state.items.some((item) => item.id === before)) await show(before, tab);
      else if (spec.compact && state.items.length && !window.matchMedia("(max-width: 860px)").matches) await show(state.items[0].id);
    } catch (error) {
      if (mine !== ticket) return undefined;
      const retry = failed(error, () => {
        // 刷新成功后回到原来选中的那一项
        state.current = before;
        load(true, tab);
      });
      if (spec.compact) bench.replaceChildren(h("section", { class: "card bench-empty" }, retry));
      else list.replaceChildren(retry);
    }
    return undefined;
  }

  async function open(id) {
    if (id === state.current || !(await canLeave())) return;
    await show(id);
  }

  function frame(picture, head, ...body) {
    detail.replaceChildren(
      h("section", { class: "card detail-head" }, h("span", { class: "back" }, button("", { iconName: "back", title: `返回${spec.noun}列表`, onclick: close })), picture, head),
      ...body,
    );
    if (window.matchMedia("(max-width: 860px)").matches) window.scrollTo({ top: 0 });
  }

  async function show(id, tab = editor?.tab) {
    ticket += 1;
    const mine = ticket;
    state.current = id;
    editor = null;
    drawHead = () => {};
    drawList();
    drawDetail();
    const item = state.items.find((x) => x.id === id);
    const body = h("div", {}, loading());
    const hint = h("p", { class: "notice", hidden: true });
    const title = h("h3", {});
    const about = h("p", {});
    const face = h("span", { class: "face" });
    const actions = h("div", { class: "detail-actions" });
    const reset = async () => {
      if (!(await confirm("全部跟随默认？", spec.resetText, "恢复"))) return;
      const done = () => {
        item.own = [];
      };
      if ((await act(item, "group/reset", "已恢复为跟随默认", done)) && state.current === id) await show(id);
    };
    drawHead = () => {
      title.textContent = item.name || item.id;
      face.replaceChildren(avatar(item, 44));
      about.textContent = spec.about(item).filter(Boolean).join(" · ");
      actions.replaceChildren(...[item.own.length && button("全部跟随默认", { iconName: "undo", small: true, onclick: reset }), ...spec.actions(item, { act, remove })].filter(Boolean));
    };
    frame(face, h("div", { class: "detail-copy" }, title, about), hint, body);
    detail.querySelector(".detail-head").append(actions);
    drawHead();
    try {
      const result = await api(spec.detail, { platform_id: state.platform, [spec.key]: id });
      if (mine !== ticket) return;
      hint.textContent = spec.note?.(result) ?? "";
      hint.hidden = !hint.textContent;
      const current = makeEditor(body, spec.kind, (saved) => {
        // 机器人的人格设置是整个平台共用的，不算单独设置
        if (!spec.compact) item.own = Object.keys(saved.sections).filter((name) => saved.sections[name].own);
        spec.saved?.(item, saved);
        // 保存期间可能已经切到别的页面
        if (!bench.isConnected) return;
        drawAll();
        if (state.current === id) drawHead();
      });
      if (tab) current.tab = tab;
      editor = current;
      current.show(platform(), result);
    } catch (error) {
      if (mine === ticket) body.replaceChildren(h("section", { class: "card" }, failed(error, () => show(id, tab))));
    }
  }

  /** 对一个条目执行操作，成功后用 done 更新它并重画；返回页面是否还在。 */
  async function act(item, path, message, done, extra = {}) {
    try {
      await api(path, { platform_id: state.platform, [spec.key]: item.id, ...extra });
    } catch (error) {
      toast(error.message, "error");
      return false;
    }
    toast(message);
    done();
    if (!bench.isConnected) return false;
    drawAll();
    // 等待期间可能已经切到别的条目
    if (state.current === item.id) drawHead();
    return true;
  }

  function remove(item) {
    state.items = state.items.filter((x) => x !== item);
    if (state.current !== item.id) return;
    state.current = "";
    drawDetail();
  }

  async function close() {
    if (!(await canLeave())) return;
    ticket += 1;
    state.current = "";
    drawList();
    drawDetail();
  }

  return load();
}

function avatar(item, size = 34) {
  if (item.device) return h("span", { class: "avatar device", style: `width:${size}px;height:${size}px` }, icon(item.device, Math.round(size * 0.56)));
  const letter = h("span", { class: "avatar", style: `width:${size}px;height:${size}px` }, (item.name || item.id).trim().slice(0, 1).toUpperCase());
  if (item.avatar) {
    const img = h("img", { src: item.avatar, alt: "", loading: "lazy", referrerpolicy: "no-referrer", onerror: () => img.remove() });
    letter.append(img);
  }
  return letter;
}

// ---------- 群聊管理 ----------

const sum = (items, key) => items.reduce((total, item) => total + item[key], 0).toLocaleString("zh-CN");

/** 右上角的广播。 */
const broadcastExtra = (label, chat, picked) => ({
  label,
  icon: "megaphone",
  about: () => `${platform().label}（${state.platform}）`,
  view: () => broadcastView({ api, upload, platform: platform(), items: state.items.filter(picked), chat }),
});

const groupBench = () => ({
  kind: "group",
  noun: "群",
  key: "group_id",
  list: "groups",
  detail: "group",
  search: "搜索群名或群号",
  none: "还没有群",
  unlisted: "这个平台不提供群列表，这里只显示机器人收到过消息的群",
  resetText: "这个群单独设置的内容会被清除，黑名单、宵禁、发言数据和分析报告保留。",
  extra: broadcastExtra("群广播", false, (g) => g.joined),
  bulk: {
    filter: "left",
    label: "删除全部已退出群的数据",
    async run(button) {
      const gone = state.items.filter((g) => g.gone);
      const kept = state.items.filter((g) => !g.joined).length - gone.length;
      const note = kept ? `另有 ${kept} 个群可能属于没有连接的机器人账号，不能确定是否已退出，这次不会删除。` : "";
      if (!gone.length) {
        toast(note || "没有已退出的群", "error");
        return false;
      }
      if (!(await confirm(`删除 ${gone.length} 个已退出群的数据？`, `这些群的设置、黑名单、宵禁、发言统计和分析报告都会删除，不能恢复；余额和有效期会保留。${note}`, "全部删除", true))) return false;
      return busy(button, async () => {
        try {
          const { deleted } = await api("group/clean", { platform_id: state.platform, ids: gone.map((g) => g.id) });
          toast(`已删除 ${deleted.length} 个群的数据`);
          return true;
        } catch (error) {
          toast(error.message, "error");
          return false;
        }
      });
    },
  },
  metrics: (items) => [
    ["群聊", items.filter((g) => g.joined).length, "个", `今天 ${items.filter((g) => g.today).length} 个群有人发言`],
    ["今日发言", sum(items, "today"), "条", `昨日 ${sum(items, "yesterday")} 条`],
    ["分析报告", sum(items, "reports"), "份", `${items.filter((g) => g.auto.length).length} 个群开启了定时发送`],
    ["单独设置", items.filter((g) => g.own.length).length, "个群", `${items.filter((g) => g.curfew).length} 个群有宵禁`],
  ],
  filters: (items) => [
    ["all", "全部", () => true],
    ["auto", "定时发送", (g) => g.auto.length],
    ["own", "单独设置", (g) => g.own.length || g.curfew],
    items.some((g) => !g.joined) && ["left", "已退出", (g) => !g.joined],
  ],
  faded: (g) => !g.joined,
  sub: (g) => [g.member_count && `${g.member_count} 人`, g.today && `今日 ${g.today}`, !g.joined && "已退出"],
  marks: (g) => [
    g.auto.length > 0 && h("span", { class: "mark", title: `定时发送：${g.auto.join("、")}` }, icon("clock", 15)),
    g.curfew && h("span", { class: "mark", title: "设置了宵禁" }, icon("moon", 15)),
  ],
  about: (g) => [g.id, g.member_count && `${g.member_count} 人`, !g.joined && "机器人已不在这个群"],
  saved: (g, saved) => {
    g.curfew = Boolean(saved.curfew);
  },
  actions: (g, { act, remove }) => [
    g.joined &&
      state.listed &&
      platform().caps.includes("leave") &&
      button("退群", {
        iconName: "exit",
        small: true,
        kind: "text-danger",
        onclick: async () => {
          if (!(await confirm("让机器人退出这个群？", `机器人会退出「${g.name || g.id}」，这个群的设置会保留。`, "退群", true))) return;
          await act(g, "account/leave", "已退出", () => {
            g.joined = false;
          });
        },
      }),
    !g.joined &&
      button("删除数据", {
        iconName: "trash",
        small: true,
        kind: "text-danger",
        onclick: async () => {
          if (await confirm("删除这个群的数据？", "设置、黑名单、宵禁、发言统计和分析报告都会删除，不能恢复；余额和有效期会保留。", "删除", true)) await act(g, "group/delete", "已删除", () => remove(g));
        },
      }),
  ],
});

// ---------- 私聊管理 ----------

const timeText = (seconds) => new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false });
const dateText = (seconds) => new Date(seconds * 1000).toLocaleDateString("zh-CN");

const chatBench = () => ({
  kind: "chat",
  noun: "私聊",
  key: "chat_id",
  list: "chats",
  detail: "chat",
  search: "搜索昵称或账号",
  none: "还没有好友，也没有人私聊过机器人",
  unlisted: "没有获取到好友列表，这里只显示私聊过机器人的人",
  resetText: "这个私聊单独设置的内容会被清除，发言数据保留。",
  extra: broadcastExtra("私聊广播", true, (c) => c.friend !== false && !c.device),
  metrics: (items) => [
    state.listed ? ["好友", items.filter((c) => c.friend).length, "个"] : ["私聊", items.length, "个"],
    ["单独设置", items.filter((c) => c.own.length).length, "个私聊", `${items.filter((c) => c.paused).length} 个暂停回应`],
    ["今日发言", sum(items, "today"), "条", `昨日 ${sum(items, "yesterday")} 条`],
    ["近 7 天活跃", items.filter((c) => c.last_seen * 1000 > Date.now() - 7 * 86400000).length, "个私聊"],
  ],
  filters: (items) => [
    ["all", "全部", () => true],
    ["own", "单独设置", (c) => c.own.length || c.paused],
    items.some((c) => c.friend === false) && ["stranger", "非好友", (c) => c.friend === false],
  ],
  faded: () => false,
  sub: (c) => [c.device && "自己的设备", c.today && `今日 ${c.today}`, c.friend === false && "非好友"],
  marks: (c) => (c.paused ? h("span", { class: "mark", title: `暂停回应到 ${timeText(c.paused)}` }, icon("pause", 15)) : null),
  about: (c) => [c.device ? "机器人账号自己的设备" : c.id, c.friend === false && "不是好友", c.last_seen && `最近私聊 ${dateText(c.last_seen)}`, c.paused && `暂停回应到 ${timeText(c.paused)}`],
  note: (result) => (result.exempt ? "此人是机器人管理员或审批员，「私聊回应」和「违禁与刷屏」对此人不生效。" : ""),
  actions: (c, { act, remove }) => [
    c.paused &&
      button("恢复回应", {
        iconName: "play",
        small: true,
        onclick: () =>
          act(c, "chat/resume", "已恢复", () => {
            c.paused = 0;
          }),
      }),
    c.friend &&
      button("删除好友", {
        iconName: "trash",
        small: true,
        kind: "text-danger",
        onclick: async () => {
          if (!(await confirm("删除这个好友？", `会从机器人的好友里删除 ${c.name || "未命名"}（${c.id}），单独设置的内容会保留。`, "删除", true))) return;
          const done = () => {
            c.friend = false;
          };
          await act(c, "account/friend/delete", "已删除", done, { user_id: c.id });
        },
      }),
    !c.friend &&
      !c.device &&
      button("删除数据", {
        iconName: "trash",
        small: true,
        kind: "text-danger",
        onclick: async () => {
          if (await confirm("删除这个私聊的数据？", "单独设置的内容和发言统计都会删除，不能恢复；余额和有效期会保留，对方再次私聊时会重新出现在列表里。", "删除", true)) await act(c, "chat/delete", "已删除", () => remove(c));
        },
      }),
  ],
});

// ---------- bot管理 ----------

const BOT_CAPS = ["bot_name", "bot_avatar", "bot_signature", "bot_status"];

const botBench = () => ({
  kind: "bot",
  noun: "机器人",
  key: "bot_id",
  list: "bots",
  detail: "bot",
  compact: true,
  none: () => {
    const has = (caps) => caps.some((cap) => platform().caps.includes(cap));
    if (has(BOT_CAPS)) return "没有在线的机器人";
    return has(["join_request", "contact_request"]) ? "没有待处理的申请；这个平台没有开放修改机器人资料的接口" : "这个平台没有开放修改机器人资料的接口";
  },
  metrics: () => [],
  filters: () => [["all", "全部", () => true]],
  faded: () => false,
  sub: (b) => [b.status],
  marks: (b) => (b.requests ? h("span", { class: "count", title: `${b.requests} 条待处理的申请` }, b.requests) : null),
  about: (b) => [b.id, b.status],
  note: (result) => (result.online ? "" : "这个账号没有连接，它收到的申请现在只能忽略。"),
  saved: (b, saved) => Object.assign(b, saved.bot, { requests: saved.requests.length }),
  actions: () => [],
});

// ---------- 默认配置 ----------

// 群聊、私聊各有一份默认；机器人账号的设置不分群和私聊
const SCOPES = {
  group: { label: "群聊", path: "group", noun: "群", kept: "，黑名单、宵禁、发言数据和分析报告保留" },
  chat: { label: "私聊", path: "chat", noun: "私聊", kept: "，发言数据保留" },
  account: { label: "机器人账号", path: "account" },
};

function renderDefaults() {
  if (!state.meta.platforms.length) return noPlatform();
  const body = h("div", {});
  const scopes = h("div", { class: "scope-bar" });
  $("view").append(platformBar(() => load()), scopes, body);

  const drawScopes = () =>
    scopes.replaceChildren(
      h(
        "div",
        { class: "segmented", role: "group", "aria-label": "默认配置的种类" },
        Object.entries(SCOPES).map(([key, { label }]) =>
          h(
            "button",
            {
              type: "button",
              class: key === state.scope ? "active" : "",
              "aria-pressed": String(key === state.scope),
              onclick: async () => {
                if (key === state.scope || !(await canLeave())) return;
                state.scope = key;
                drawScopes();
                drawActions();
                load();
              },
            },
            label,
          ),
        ),
      ),
    );

  const drawActions = () => {
    const { noun, kept } = SCOPES[state.scope];
    $("page-actions").replaceChildren(
      ...[
        noun &&
          button(`所有${noun}跟随默认`, {
            iconName: "undo",
            title: `清除这个平台所有${noun}单独设置的内容`,
            onclick: async () => {
              if (!(await confirm(`所有${noun}跟随默认？`, `「${state.platform}」所有${noun}单独设置的内容都会清除，改用这里的默认配置${kept}。`, "全部恢复", true))) return;
              try {
                await api("default/reset", { platform_id: state.platform, kind: state.scope });
                toast(`所有${noun}已恢复跟随默认`);
              } catch (error) {
                toast(error.message, "error");
              }
            },
          }),
        noun && state.meta.platforms.length > 1 && button("从其他平台复制", { iconName: "copy", onclick: copyFrom }),
      ].filter(Boolean),
    );
  };

  async function copyFrom() {
    const others = state.meta.platforms.filter((p) => p.id !== state.platform);
    let source = others[0].id;
    const ok = await dialog({
      title: "复制默认配置",
      body: [
        h("p", {}, `把选中平台的群聊和私聊默认配置复制到「${state.platform}」，原来的会被覆盖。黑名单和机器人账号的设置不会复制。`),
        select(
          others.map((p) => ({ value: p.id, label: p.name && p.id !== p.name ? `${p.id}（${p.label}）` : p.label })),
          source,
          (value) => {
            source = value;
          },
          { label: "来源平台" },
        ),
      ],
      actions: [
        { label: "取消", value: false },
        { label: "复制", value: true, kind: "primary" },
      ],
    });
    if (!ok) return;
    try {
      await api("default/copy", { platform_id: state.platform, source });
      toast("已复制");
      load();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  async function load(last = "") {
    ticket += 1;
    const mine = ticket;
    const kind = state.scope;
    const tab = editor?.kind === kind ? editor.tab : last;
    editor = null;
    body.replaceChildren(loading());
    try {
      const result = await api(SCOPES[kind].path, { platform_id: state.platform });
      if (mine !== ticket) return;
      editor = makeEditor(body, kind);
      if (tab) editor.tab = tab;
      editor.show(platform(), result);
    } catch (error) {
      if (mine === ticket) body.replaceChildren(h("section", { class: "card" }, failed(error, () => load(tab))));
    }
  }

  drawScopes();
  drawActions();
  return load();
}

// ---------- 价格管理 ----------

function renderMoney() {
  const watch = (check) => {
    unsaved = check;
  };
  renderBilling({
    root: $("view"),
    api,
    canLeave,
    platforms: state.meta.platforms,
    platform: () => state.platform,
    platformBar,
    watch,
    settings: {
      get saved() {
        return state.meta.settings;
      },
      save: async (changes) => {
        const { settings } = await api("settings", { ...state.meta.settings, ...changes });
        state.meta.settings = settings;
        return settings;
      },
      watch,
    },
  });
}

// ---------- 平台能力 ----------

function renderCaps() {
  const inUse = new Set(state.meta.platforms.map((p) => p.name));
  const rows = [...state.meta.capability_table].sort((a, b) => inUse.has(b.name) - inUse.has(a.name) || b.caps.length - a.caps.length);
  const full = rows.filter((r) => r.caps.length);
  const none = rows.filter((r) => !r.caps.length);
  $("view").append(
    h(
      "section",
      { class: "card table-card" },
      h(
        "div",
        { class: "table-scroll", tabIndex: 0, role: "region", "aria-label": "平台能力表" },
        h(
          "table",
          { class: "caps" },
          h(
            "thead",
            {},
            h(
              "tr",
              {},
              h("th", { scope: "col" }, "功能"),
              full.map((p) =>
                h("th", { scope: "col", class: inUse.has(p.name) ? "used" : "", title: inUse.has(p.name) ? `${p.label}（已启用）` : p.label }, logo(p.name, 24), h("span", {}, p.label.replace("机器人", "").replace("（Webhook）", " Webhook"))),
              ),
            ),
          ),
          h(
            "tbody",
            {},
            Object.entries(state.meta.caps).map(([key, label]) =>
              h(
                "tr",
                {},
                h("th", { scope: "row" }, label),
                full.map((p) => {
                  const ok = p.caps.includes(key);
                  return h("td", { class: inUse.has(p.name) ? "used" : "" }, ok ? h("span", { class: "yes", title: "支持" }, icon("check", 18)) : h("span", { class: "no", title: "不支持" }, "–"));
                }),
              ),
            ),
          ),
        ),
      ),
    ),
    h("p", { class: "muted footnote" }, "浅色底的列是已启用的平台。QQ 官方机器人的管理功能只在频道里有效，QQ 群没有开放这些接口。"),
    none.length
      ? h("section", { class: "card none-list" }, h("h3", {}, "没有开放管理接口的平台"), h("div", {}, none.map((p) => h("span", { class: `none-item${inUse.has(p.name) ? " used" : ""}` }, logo(p.name, 20), p.label))))
      : "",
  );
}

// ---------- 全局设置 ----------

function renderSettings() {
  let draft = { ...state.meta.settings };
  const holder = h("div", { class: "cards" });
  const foot = h("div", { class: "card-foot" });
  const dirty = () => JSON.stringify(draft) !== JSON.stringify(state.meta.settings);
  unsaved = () => (dirty() ? "全局设置" : "");
  const update = () => {
    foot.classList.toggle("dirty", dirty());
    for (const btn of foot.querySelectorAll("button")) btn.disabled = !dirty();
  };
  const set = (key) => (value) => {
    draft[key] = value;
    update();
  };
  const section = (title, desc, ...rows) => h("section", { class: "card" }, h("header", { class: "card-head" }, h("div", {}, h("h3", {}, title), h("p", {}, desc))), h("div", { class: "card-body" }, rows));
  const draw = () => {
    const prompt = h("textarea", { class: "input", rows: 8, maxlength: 5000, "aria-label": "@ 说明", oninput: () => set("at_prompt")(prompt.value) });
    prompt.value = draft.at_prompt;
    const opened = [...holder.querySelectorAll("details")].map((x) => x.open);
    holder.replaceChildren(
      section(
        "管理员",
        "机器人管理员能用全部指令，会收到申请通知，也不受使用名单和收费限制",
        row("管理员账号", "本插件以这里填的为准；不填则使用 AstrBot 的管理员 ID。给机器人发送 /sid 可以查看自己的账号", tags(draft.admins, set("admins"), { label: "管理员账号", placeholder: "输入账号后按回车，可一次粘贴多个" }), { stack: true }),
      ),
      section(
        "大模型工具",
        "让机器人在对话里帮忙管理群，比如「把他禁言 10 分钟」",
        row(
          "bot使用工具前对发言人鉴权",
          "开启后只有发言人自己有权限时才会执行，权限和各群的指令权限设置一致；关闭时机器人可以自己决定禁言、改名片等。踢人和拉黑始终鉴权",
          toggle(draft.llm_auth, set("llm_auth"), "bot使用工具前对发言人鉴权"),
        ),
      ),
      section(
        "@ 群友",
        "只在 QQ 群聊生效：大模型查到群友的 QQ 号后，可以在回复里真正 @ 对方；流式回复不支持",
        row("允许大模型 @ 群友", null, toggle(draft.at_enabled, set("at_enabled"), "允许大模型 @ 群友")),
        row("@全体权限验证", "开启后只有群主、管理员或机器人管理员的消息才能让大模型 @全体", toggle(draft.at_all_auth, set("at_all_auth"), "@全体权限验证")),
        row("@ 说明", "在 QQ 群聊里随每条消息临时发给大模型，不写进对话历史，清空则用默认内容", prompt, { stack: true }),
      ),
      section(
        "刷屏判定",
        "同一个人连续快速发送多条消息时判定为刷屏，禁言时长在各群的「违禁与刷屏」里设置",
        row("连续消息条数", null, number(draft.spam_count, set("spam_count"), { min: 2, max: 50, label: "连续消息条数", suffix: "条" })),
        row("消息间隔", "相邻两条消息的间隔小于这个值时计入刷屏", number(draft.spam_interval, set("spam_interval"), { min: 0.1, max: 60, step: 0.1, label: "消息间隔", suffix: "秒" })),
      ),
      section(
        "广播",
        "「广播」指令和页面上的广播都用这里的设置",
        row("发送间隔", "每发一个会话后随机等待，最长等这么久；间隔太短容易被平台限制", number(draft.broadcast_delay, set("broadcast_delay"), { max: 60, step: 0.1, label: "发送间隔", suffix: "秒" })),
      ),
      section("模型与提示词", "数据统计和说说用的模型和提示词，以及聊天文字的保留时间", ...statsSettings(state.meta, draft, set)),
      ...sandboxSettings({ api, upload, download, saved: state.meta.settings }, draft, set, section, draw),
    );
    holder.querySelectorAll("details").forEach((x, i) => {
      x.open = opened[i] ?? false;
    });
    update();
  };
  const save = button("保存", {
    kind: "primary",
    onclick: async () => {
      if (Object.values(draft).includes(null)) return toast("有数值没有填写或超出范围，请检查标红的输入框", "error");
      await busy(save, async () => {
        try {
          const { settings } = await api("settings", draft);
          state.meta.settings = settings;
          draft = { ...settings };
          toast("已保存");
          draw();
        } catch (error) {
          toast(error.message, "error");
        }
      });
      return update();
    },
  });
  foot.append(
    h("span", { class: "spacer" }),
    button("撤销", {
      onclick: () => {
        draft = { ...state.meta.settings };
        draw();
      },
    }),
    save,
  );
  $("view").append(holder, h("section", { class: "card save-card" }, foot));
  draw();
}

// ---------- 启动 ----------

async function start() {
  $("brand-mark").replaceChildren(icon("groups", 20));
  $("view").replaceChildren(loading());
  await bridge.ready();
  bridge.onContext((context) => {
    document.documentElement.dataset.theme = context?.isDark ? "dark" : "light";
  });
  try {
    state.meta = await bootstrap();
    state.platform = state.meta.platforms[0]?.id ?? "";
    render();
  } catch (error) {
    $("view").replaceChildren(h("section", { class: "card" }, failed(error, start)));
  }
}

window.addEventListener("beforeunload", (event) => {
  if (editor?.changed.length || unsaved()) event.preventDefault();
});

start();
