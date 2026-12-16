// 社交管理页面入口：导航、群聊与私聊列表、其他管理、默认配置、能力表、全局设置

import { Editor } from "./editor.js?v=1.0.0-7";
import { LOGOS } from "./logos.js?v=1.0.0";
import { busy, button, confirm, dialog, empty, h, icon, loading, number, row, select, toast, toggle } from "./ui.js?v=1.0.0-4";

const bridge = window.AstrBotPluginView;
const $ = (id) => document.getElementById(id);

const VIEWS = {
  groups: { label: "群聊管理", icon: "groups", desc: "每个群可以跟随平台默认，也可以单独设置" },
  chats: { label: "私聊管理", icon: "chat", desc: "每个私聊可以跟随平台默认，也可以单独设置" },
  bots: { label: "bot管理", icon: "bot", desc: "机器人自己的昵称、头像、签名和状态，以及每个人格对应的资料" },
  others: { label: "其他管理", icon: "layers", desc: "不属于某个群或私聊的事项，按平台分开处理" },
  defaults: { label: "默认配置", icon: "sliders", desc: "没有单独设置的群和私聊都使用这里的配置，每个平台各有一份" },
  caps: { label: "平台能力", icon: "grid", desc: "各平台接口开放的功能不同，用不了的指令和设置会自动隐藏" },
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
let settingsDirty = () => false;

const api = (path, body = {}) => bridge.apiPost(path, body);
const platform = () => state.meta.platforms.find((p) => p.id === state.platform);

function logo(name, size = 22) {
  return LOGOS[name]
    ? h("img", { class: "logo", src: LOGOS[name], alt: "", width: String(size), height: String(size) })
    : h("span", { class: "logo fallback", style: `width:${size}px;height:${size}px` }, icon("groups", size - 6));
}

// ---------- 框架 ----------

async function canLeave() {
  if (editor && !(await editor.canLeave())) return false;
  if (settingsDirty()) return confirm("放弃未保存的修改？", "全局设置还没有保存，离开后会丢失。", "放弃修改", true);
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
  settingsDirty = () => false;
  renderNav();
  const view = VIEWS[state.view];
  $("page-title").textContent = view.label;
  $("page-desc").textContent = view.desc;
  $("page-actions").replaceChildren();
  $("view").replaceChildren();
  ({ groups: () => renderBench(groupBench()), chats: () => renderBench(chatBench()), bots: () => renderBench(botBench()), others: renderOthers, defaults: renderDefaults, caps: renderCaps, settings: renderSettings })[state.view]();
}

function makeEditor(root, kind, onsaved) {
  return new Editor(root, { api, upload: (path, file) => bridge.upload(path, file), meta: state.meta, onsaved, kind });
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
 *   kind 设置的种类；noun 称呼；key 接口里的编号字段；list / detail 接口
 *   metrics(items) 顶部数字；filters(items) 筛选；sub(item) 列表小字；marks(item) 列表图标；faded(item) 是否变淡
 *   compact 为 true 时是没有搜索和数字的窄列表，打开页面就选中第一项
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
  const detail = h("div", { class: "detail" });
  const bench = h(
    "div",
    { class: `workbench${spec.compact ? " narrow" : ""}` },
    h("aside", { class: `card list-panel${spec.compact ? " panel-nav" : ""}` }, !spec.compact && h("div", { class: "list-head" }, h("label", { class: "search" }, icon("search", 16), search), filters), note, list),
    detail,
  );
  // 重画当前详情的标题和按钮，不动正在编辑的内容
  let drawHead = () => {};
  $("view").append(platformBar(load), ...(spec.compact ? [] : [metrics]), bench);
  $("page-actions").append(
    button("刷新", {
      iconName: "refresh",
      onclick: async (event) => {
        if (await canLeave()) await busy(event.target.closest("button"), () => load(true));
      },
    }),
  );

  function drawAll() {
    metrics.replaceChildren(...spec.metrics(state.items).map(([label, value, unit]) => h("div", { class: "metric" }, h("span", {}, label), h("strong", {}, value, h("em", {}, unit)))));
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
                h("span", { class: "group-sub" }, [item.name && item.id, ...spec.sub(item)].filter(Boolean).join(" · ")),
              ),
              spec.marks(item),
              item.own.length ? h("span", { class: "mark", title: `单独设置了：${item.own.map((s) => state.meta.sections[s]).join("、")}` }, icon("sliders", 15)) : null,
            ),
          )
        : [empty(state.items.length ? `没有符合条件的${spec.noun}` : typeof spec.none === "function" ? spec.none() : spec.none)]),
    );
  }

  function drawDetail() {
    bench.classList.toggle("opened", Boolean(state.current));
    if (state.current) return;
    editor = null;
    detail.replaceChildren(h("section", { class: "card" }, empty(`从左边选择一个${spec.noun}开始设置`)));
  }

  async function load(keep = false) {
    ticket += 1;
    const mine = ticket;
    const before = keep === true ? state.current : "";
    state.current = "";
    state.items = [];
    metrics.replaceChildren();
    if (spec.compact) bench.replaceChildren(h("section", { class: "card bench-empty" }, loading()));
    else list.replaceChildren(loading());
    note.hidden = true;
    drawDetail();
    try {
      if (keep === true) {
        const meta = await bridge.apiGet("bootstrap");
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
      drawAll();
      if (before && state.items.some((item) => item.id === before)) await show(before);
      else if (spec.compact && state.items.length && !window.matchMedia("(max-width: 860px)").matches) await show(state.items[0].id);
    } catch (error) {
      if (mine !== ticket) return undefined;
      if (spec.compact) bench.replaceChildren(h("section", { class: "card bench-empty" }, empty(error.message)));
      else list.replaceChildren(empty(error.message));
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

  async function show(id) {
    ticket += 1;
    const mine = ticket;
    const tab = editor?.tab;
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
      if (mine === ticket) body.replaceChildren(h("section", { class: "card" }, empty(error.message)));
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
  const letter = h("span", { class: "avatar", style: `width:${size}px;height:${size}px` }, (item.name || item.id).trim().slice(0, 1).toUpperCase());
  if (item.avatar) {
    const img = h("img", { src: item.avatar, alt: "", loading: "lazy", referrerpolicy: "no-referrer", onerror: () => img.remove() });
    letter.append(img);
  }
  return letter;
}

// ---------- 群聊管理 ----------

const groupBench = () => ({
  kind: "group",
  noun: "群",
  key: "group_id",
  list: "groups",
  detail: "group",
  search: "搜索群名或群号",
  none: "还没有群",
  unlisted: "这个平台不提供群列表，机器人收到过消息的群才会出现在这里",
  resetText: "这个群单独设置的内容会被清除，黑名单和宵禁保留。",
  metrics: (items) => [
    ["群聊", items.filter((g) => g.joined).length, "个"],
    ["单独设置", items.filter((g) => g.own.length).length, "个群"],
    ["宵禁", items.filter((g) => g.curfew).length, "个群"],
    ["可用功能", platform().caps.length, `/ ${Object.keys(state.meta.caps).length} 项`],
  ],
  filters: (items) => [["all", "全部", () => true], ["own", "单独设置", (g) => g.own.length || g.curfew], items.some((g) => !g.joined) && ["left", "已退出", (g) => !g.joined]],
  faded: (g) => !g.joined,
  sub: (g) => [g.member_count && `${g.member_count} 人`, !g.joined && "已退出"],
  marks: (g) => g.curfew && h("span", { class: "mark", title: "设置了宵禁" }, icon("moon", 15)),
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
          if (await confirm("删除这个群的数据？", "设置、黑名单和宵禁都会删除，不能恢复。", "删除", true)) await act(g, "group/delete", "已删除", () => remove(g));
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
  unlisted: "没有拿到好友列表，私聊过机器人的人才会出现在这里",
  resetText: "这个私聊单独设置的内容会被清除。",
  metrics: (items) => [
    state.listed ? ["好友", items.filter((c) => c.friend).length, "个"] : ["私聊", items.length, "个"],
    ["单独设置", items.filter((c) => c.own.length).length, "个私聊"],
    ["暂停回应", items.filter((c) => c.paused).length, "个私聊"],
    ["近 7 天活跃", items.filter((c) => c.last_seen * 1000 > Date.now() - 7 * 86400000).length, "个私聊"],
  ],
  filters: (items) => [
    ["all", "全部", () => true],
    ["own", "单独设置", (c) => c.own.length || c.paused],
    items.some((c) => c.friend === false) && ["stranger", "非好友", (c) => c.friend === false],
  ],
  faded: () => false,
  sub: (c) => [c.friend === false && "非好友"],
  marks: (c) => (c.paused ? h("span", { class: "mark", title: `暂停回应到 ${timeText(c.paused)}` }, icon("pause", 15)) : null),
  about: (c) => [c.id, c.friend === false && "不是好友", c.last_seen && `最近私聊 ${dateText(c.last_seen)}`, c.paused && `暂停回应到 ${timeText(c.paused)}`],
  note: (result) => (result.exempt ? "TA 是机器人管理员或审批员，「私聊回应」和「违禁与刷屏」对 TA 不生效。" : ""),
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
      button("删除数据", {
        iconName: "trash",
        small: true,
        kind: "text-danger",
        onclick: async () => {
          if (await confirm("删除这个私聊的数据？", "单独设置的内容会删除，不能恢复；对方再次私聊时会重新出现在列表里。", "删除", true)) await act(c, "chat/delete", "已删除", () => remove(c));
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
  none: () => (BOT_CAPS.some((cap) => platform().caps.includes(cap)) ? "没有在线的机器人" : "这个平台没有开放修改机器人资料的接口"),
  metrics: () => [],
  filters: () => [["all", "全部", () => true]],
  faded: () => false,
  sub: (b) => [b.status],
  marks: () => null,
  about: (b) => [b.id, b.status],
  saved: (b, saved) => Object.assign(b, saved.bot),
  actions: () => [],
});

// ---------- 其他管理 ----------

const REQUEST_KINDS = { join: "进群申请", friend: "好友申请", invite: "群邀请" };

/**
 * 左边竖排的板块，新增板块在这里加一项：
 *   caps 平台支持其中一项才显示；load(platformId) 读取数据；count(data) 待处理的数量；sub(data) 列表小字
 *   draw(root, data, changed) 画右边的内容，数据变化后调用 changed(新数据)
 */
const PANELS = [
  {
    id: "requests",
    icon: "contacts",
    title: "待处理的申请",
    desc: "进群申请、好友申请和群邀请都在这里，包括被 QQ 拦下的",
    caps: ["join_request", "contact_request"],
    load: async (pid) => (await api("account/requests", { platform_id: pid })).requests,
    count: (requests) => requests.length,
    sub: (requests) => (requests.length ? "等待处理" : "没有新的申请"),
    draw: drawRequests,
  },
];

function renderOthers() {
  if (!state.meta.platforms.length) return noPlatform();
  const list = h("div", { class: "group-list" });
  const detail = h("div", { class: "detail" });
  const bench = h("div", { class: "workbench narrow" }, h("aside", { class: "card list-panel panel-nav" }, list), detail);
  const data = new Map();
  let panels = [];
  let current = "";
  $("view").append(platformBar(load), bench);
  $("page-actions").append(button("刷新", { iconName: "refresh", onclick: (event) => busy(event.target.closest("button"), () => load(true)) }));

  function drawList() {
    list.replaceChildren(
      ...panels.map((panel) => {
        const count = panel.count(data.get(panel.id));
        return h(
          "button",
          { type: "button", class: `group-item${panel.id === current ? " active" : ""}`, "aria-current": panel.id === current ? "true" : undefined, onclick: () => open(panel.id) },
          h("span", { class: "avatar symbol", style: "width:34px;height:34px" }, icon(panel.icon, 18)),
          h("span", { class: "group-copy" }, h("span", { class: "group-name" }, panel.title), h("span", { class: "group-sub" }, panel.sub(data.get(panel.id)))),
          count ? h("span", { class: "count" }, count) : null,
        );
      }),
    );
  }

  function drawDetail() {
    const panel = panels.find((x) => x.id === current);
    const body = h("div", { class: "card-body" });
    detail.replaceChildren(
      h(
        "section",
        { class: "card detail-head" },
        h("span", { class: "back" }, button("", { iconName: "back", title: "返回板块列表", onclick: () => bench.classList.remove("opened") })),
        h("span", { class: "avatar symbol", style: "width:44px;height:44px" }, icon(panel.icon, 22)),
        h("div", { class: "detail-copy" }, h("h3", {}, panel.title), h("p", {}, panel.desc)),
      ),
      h("section", { class: "card" }, body),
    );
    panel.draw(body, data.get(panel.id), (value) => {
      data.set(panel.id, value);
      drawList();
    });
  }

  // 宽屏左右都显示，手机上点开板块后只留右边
  function open(id) {
    current = id;
    bench.classList.add("opened");
    drawList();
    drawDetail();
    if (window.matchMedia("(max-width: 860px)").matches) window.scrollTo({ top: 0 });
  }

  async function load(fresh = false) {
    ticket += 1;
    const mine = ticket;
    const pid = state.platform;
    if (fresh !== true) bench.replaceChildren(h("section", { class: "card bench-empty" }, loading()));
    try {
      if (fresh === true) {
        const meta = await bridge.apiGet("bootstrap");
        if (mine !== ticket) return undefined;
        state.meta = meta;
        if (!platform()) {
          state.platform = meta.platforms[0]?.id ?? "";
          return render();
        }
        document.querySelector(".platform-bar").replaceWith(platformBar(load));
      }
      const usable = PANELS.filter((panel) => panel.caps.some((cap) => platform().caps.includes(cap)));
      const loaded = await Promise.all(usable.map((panel) => panel.load(pid)));
      if (mine !== ticket) return undefined;
      panels = usable;
      usable.forEach((panel, i) => data.set(panel.id, loaded[i]));
      if (!panels.length) {
        bench.classList.remove("opened");
        bench.replaceChildren(h("section", { class: "card bench-empty" }, empty("这个平台没有可以在这里处理的内容")));
        return undefined;
      }
      if (!panels.some((panel) => panel.id === current)) current = panels[0].id;
      bench.replaceChildren(list.parentElement, detail);
      drawList();
      drawDetail();
    } catch (error) {
      if (mine !== ticket) return undefined;
      bench.classList.remove("opened");
      bench.replaceChildren(h("section", { class: "card bench-empty" }, empty(error.message)));
    }
    return undefined;
  }

  return load();
}

const ask = (title, hint, label) => {
  const input = h("input", { class: "input", type: "text", maxlength: 100, placeholder: hint, "aria-label": title });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing) input.closest(".dialog").querySelector(".dialog-actions .btn:last-child").click();
  });
  return dialog({
    title,
    body: input,
    actions: [
      { label: "取消", value: null },
      { label, value: () => input.value.trim(), kind: "primary" },
    ],
  });
};

function drawRequests(root, requests, changed) {
  const { id: pid, online } = platform();
  const send = (btn, item, action, text = "") =>
    busy(btn, async () => {
      try {
        const result = await api("account/request", { platform_id: pid, flag: item.flag, action, text });
        toast(result.message, /失败|处理过/.test(result.message) ? "error" : "success");
        if (!root.isConnected || state.platform !== pid) return;
        requests = result.requests;
        changed(requests);
        draw();
      } catch (error) {
        toast(error.message, "error");
      }
    });
  const draw = () => {
    if (!requests.length) return root.replaceChildren(empty("没有待处理的申请"));
    return root.replaceChildren(
      ...requests.map((item) => {
        const who = `${item.nickname || "未知昵称"}（${item.user_id}）`;
        const where = item.group_id && `${item.group_name || "群"}（${item.group_id}）`;
        const approve = button("同意", {
          kind: "tonal",
          small: true,
          disabled: !online,
          onclick: async () => {
            let remark = "";
            if (item.kind === "friend") remark = await ask("同意好友申请", "好友备注，可以不写", "同意");
            if (remark !== null) await send(approve, item, "approve", remark);
          },
        });
        const refuse = button("拒绝", {
          small: true,
          disabled: !online,
          onclick: async () => {
            // 好友申请的接口不支持附带理由
            const reason = item.kind === "friend" ? "" : await ask("拒绝申请", "理由，可以不写", "拒绝");
            if (reason !== null) await send(refuse, item, "refuse", reason);
          },
        });
        const ignore = button("忽略", {
          small: true,
          title: "只从这里移除，不同意也不拒绝，对方不会收到结果",
          onclick: () => send(ignore, item, "ignore"),
        });
        const reject = button("拉黑", {
          small: true,
          kind: "text-danger",
          disabled: !online,
          onclick: async () => {
            const target = item.kind === "invite" ? `群 ${where}` : who;
            const effect = { join: "以后申请进这个群会自动拒绝", friend: "以后加好友、拉机器人进群会自动拒绝", invite: "以后邀请机器人进这个群会自动拒绝" }[item.kind];
            if (await confirm("拒绝并拉黑？", `会拉黑 ${target}，${effect}。`, "拉黑", true)) await send(reject, item, "reject");
          },
        });
        return h(
          "div",
          { class: "contact-item" },
          h(
            "div",
            { class: "contact-copy" },
            h("div", { class: "config-title" }, h("span", { class: "badge" }, REQUEST_KINDS[item.kind]), item.filtered && h("span", { class: "badge warn", title: "被 QQ 判定为可疑或过滤掉的申请" }, "被拦下"), who),
            h("div", { class: "config-hint" }, [where, item.comment && `验证信息：${item.comment}`, item.source && `来源：${item.source}`, item.note, timeText(item.time)].filter(Boolean).join(" · ")),
          ),
          h("div", { class: "contact-actions" }, approve, refuse, ignore, reject),
        );
      }),
    );
  };
  draw();
}

// ---------- 默认配置 ----------

// 群聊、私聊各有一份默认；机器人账号的设置不分群和私聊
const SCOPES = {
  group: { label: "群聊", path: "group", noun: "群", kept: "，黑名单和宵禁保留" },
  chat: { label: "私聊", path: "chat", noun: "私聊", kept: "" },
  account: { label: "机器人账号", path: "account" },
};

function renderDefaults() {
  if (!state.meta.platforms.length) return noPlatform();
  const body = h("div", {});
  const scopes = h("div", { class: "scope-bar" });
  $("view").append(platformBar(load), scopes, body);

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

  async function load() {
    ticket += 1;
    const mine = ticket;
    const kind = state.scope;
    const tab = editor?.kind === kind ? editor.tab : "";
    editor = null;
    body.replaceChildren(loading());
    try {
      const result = await api(SCOPES[kind].path, { platform_id: state.platform });
      if (mine !== ticket) return;
      editor = makeEditor(body, kind);
      if (tab) editor.tab = tab;
      editor.show(platform(), result);
    } catch (error) {
      if (mine === ticket) body.replaceChildren(h("section", { class: "card" }, empty(error.message)));
    }
  }

  drawScopes();
  drawActions();
  return load();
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
  settingsDirty = dirty;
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
    holder.replaceChildren(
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
        "刷屏判定",
        "同一个人连续多条消息都发得很快就算刷屏，禁言时长在各群的「违禁与刷屏」里设置",
        row("连续消息条数", null, number(draft.spam_count, set("spam_count"), { min: 2, max: 50, label: "连续消息条数", suffix: "条" })),
        row("消息间隔", "相邻两条的间隔小于这个值才算", number(draft.spam_interval, set("spam_interval"), { min: 0.1, max: 60, step: 0.1, label: "消息间隔", suffix: "秒" })),
      ),
      section("入群欢迎", "所有群共用", row("延迟发送", "等新成员加载完聊天界面再发，避免看不到", number(draft.welcome_delay, set("welcome_delay"), { max: 60, step: 0.5, label: "延迟发送", suffix: "秒" }))),
    );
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
    state.meta = await bridge.apiGet("bootstrap");
    state.platform = state.meta.platforms[0]?.id ?? "";
    render();
  } catch (error) {
    $("view").replaceChildren(
      h("section", { class: "card" }, empty(error.message || "加载失败", button("重试", { kind: "tonal", onclick: () => start() }))),
    );
  }
}

window.addEventListener("beforeunload", (event) => {
  if (editor?.changed.length || settingsDirty()) event.preventDefault();
});

start();
