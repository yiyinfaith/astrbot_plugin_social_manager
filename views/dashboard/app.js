// 社交管理页面入口：导航、平台与群列表、能力表、全局设置

import { ACCOUNT_TABS, Editor } from "./editor.js?v=1.0.0-2";
import { LOGOS } from "./logos.js?v=1.0.0";
import { busy, button, confirm, dialog, empty, h, icon, loading, number, row, select, toast, toggle } from "./ui.js?v=1.0.0-1";

const bridge = window.AstrBotPluginView;
const $ = (id) => document.getElementById(id);

const VIEWS = {
  groups: { label: "群聊管理", icon: "groups", desc: "每个群可以跟随平台默认，也可以单独设置" },
  account: { label: "好友与申请", icon: "contacts", desc: "好友、群邀请和机器人自己的动态，每个平台各有一份" },
  defaults: { label: "默认配置", icon: "sliders", desc: "没有单独设置的群都使用这里的配置，每个平台各有一份" },
  caps: { label: "平台能力", icon: "grid", desc: "各平台接口开放的功能不同，用不了的指令和设置会自动隐藏" },
  settings: { label: "全局设置", icon: "cog", desc: "对所有平台和群生效" },
};

const state = {
  view: "groups",
  meta: null,
  platform: "",
  groups: [],
  listed: true,
  group: "",
  filter: "all",
  query: "",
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
  state.view = view;
  state.group = "";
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
  ({ groups: renderGroups, account: renderAccount, defaults: renderDefaults, caps: renderCaps, settings: renderSettings })[state.view]();
}

function makeEditor(root, onsaved, extra = {}) {
  return new Editor(root, { api, upload: (path, file) => bridge.upload(path, file), meta: state.meta, onsaved, ...extra });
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
            state.group = "";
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

// ---------- 群聊管理 ----------

function renderGroups() {
  if (!state.meta.platforms.length) return noPlatform();
  const metrics = h("div", { class: "metrics" });
  const list = h("div", { class: "group-list" });
  const search = h("input", {
    type: "search",
    placeholder: "搜索群名或群号",
    "aria-label": "搜索群",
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
    { class: "workbench" },
    h("aside", { class: "card list-panel" }, h("div", { class: "list-head" }, h("label", { class: "search" }, icon("search", 16), search), filters), note, list),
    detail,
  );
  $("view").append(platformBar(load), metrics, bench);
  $("page-actions").append(
    button("刷新", {
      iconName: "refresh",
      onclick: async (event) => {
        if (await canLeave()) await busy(event.target.closest("button"), () => load(true));
      },
    }),
  );

  const picked = (g) => state.filter === "all" || (state.filter === "own" ? g.own.length || g.curfew : !g.joined);

  function drawMetrics() {
    const joined = state.groups.filter((g) => g.joined);
    const caps = platform().caps.length;
    metrics.replaceChildren(
      ...[
        ["群聊", joined.length, "个"],
        ["单独设置", state.groups.filter((g) => g.own.length).length, "个群"],
        ["宵禁", state.groups.filter((g) => g.curfew).length, "个群"],
        ["可用功能", caps, `/ ${Object.keys(state.meta.caps).length} 项`],
      ].map(([label, value, unit]) => h("div", { class: "metric" }, h("span", {}, label), h("strong", {}, value, h("em", {}, unit)))),
    );
  }

  function drawList() {
    const left = state.groups.filter((g) => !g.joined).length;
    if (state.filter === "left" && !left) state.filter = "all";
    filters.replaceChildren(
      ...[
        ["all", "全部"],
        ["own", "单独设置"],
        left ? ["left", "已退出"] : null,
      ]
        .filter(Boolean)
        .map(([key, label]) =>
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
    note.textContent = state.listed ? "" : "这个平台不提供群列表，机器人收到过消息的群才会出现在这里";
    note.hidden = state.listed;
    const query = state.query.trim().toLowerCase();
    const rows = state.groups.filter((g) => picked(g) && (!query || g.name.toLowerCase().includes(query) || g.id.toLowerCase().includes(query)));
    list.replaceChildren(
      ...(rows.length
        ? rows.map((g) =>
            h(
              "button",
              { type: "button", class: `group-item${g.id === state.group ? " active" : ""}${g.joined ? "" : " left"}`, onclick: () => open(g.id) },
              avatar(g),
              h(
                "span",
                { class: "group-copy" },
                h("span", { class: "group-name" }, g.name || g.id),
                h("span", { class: "group-sub" }, g.name ? g.id : "", g.member_count ? ` · ${g.member_count} 人` : "", g.joined ? "" : " · 已退出"),
              ),
              g.curfew && h("span", { class: "mark", title: "设置了宵禁" }, icon("moon", 15)),
              g.own.length ? h("span", { class: "mark", title: `单独设置了：${g.own.map((s) => state.meta.sections[s]).join("、")}` }, icon("sliders", 15)) : null,
            ),
          )
        : [empty(state.groups.length ? "没有符合条件的群" : "还没有群")]),
    );
  }

  function drawDetail() {
    bench.classList.toggle("opened", Boolean(state.group));
    if (state.group) return;
    editor = null;
    detail.replaceChildren(h("section", { class: "card" }, empty("从左边选择一个群开始设置")));
  }

  async function load(keep = false) {
    ticket += 1;
    const mine = ticket;
    const before = keep === true ? state.group : "";
    state.group = "";
    state.groups = [];
    metrics.replaceChildren();
    list.replaceChildren(loading());
    note.hidden = true;
    drawDetail();
    try {
      if (keep === true) state.meta = await bridge.apiGet("bootstrap");
      if (!platform()) {
        state.platform = state.meta.platforms[0]?.id ?? "";
        return render();
      }
      if (keep === true) document.querySelector(".platform-bar").replaceWith(platformBar(load));
      const result = await api("groups", { platform_id: state.platform });
      if (mine !== ticket) return undefined;
      state.groups = result.groups;
      state.listed = result.listed;
      drawMetrics();
      drawList();
      if (before && state.groups.some((g) => g.id === before)) await show(before);
    } catch (error) {
      if (mine !== ticket) return undefined;
      list.replaceChildren(empty(error.message));
    }
    return undefined;
  }

  async function open(id) {
    if (id === state.group || !(await canLeave())) return;
    await show(id);
  }

  async function show(id) {
    ticket += 1;
    const mine = ticket;
    const info = state.groups.find((g) => g.id === id);
    const tab = editor?.tab;
    state.group = id;
    editor = null;
    drawList();
    drawDetail();
    const body = h("div", {}, loading());
    const actions = h("div", { class: "detail-actions" });
    detail.replaceChildren(
      h(
        "section",
        { class: "card detail-head" },
        h("span", { class: "back" }, button("", { iconName: "back", title: "返回群列表", onclick: close })),
        avatar(info, 44),
        h(
          "div",
          { class: "detail-copy" },
          h("h3", {}, info.name || info.id),
          h("p", {}, [info.id, info.member_count && `${info.member_count} 人`, !info.joined && "机器人已不在这个群"].filter(Boolean).join(" · ")),
        ),
        actions,
      ),
      body,
    );
    if (window.matchMedia("(max-width: 860px)").matches) window.scrollTo({ top: 0 });
    try {
      const result = await api("group", { platform_id: state.platform, group_id: id });
      if (mine !== ticket) return;
      const current = makeEditor(body, (saved) => sync(saved));
      if (tab) current.tab = tab;
      editor = current;
      current.show(platform(), result);
      drawActions();
    } catch (error) {
      if (mine === ticket) body.replaceChildren(h("section", { class: "card" }, empty(error.message)));
    }

    function drawActions() {
      actions.replaceChildren(
        info.own.length
          ? button("全部跟随默认", {
              iconName: "undo",
              small: true,
              onclick: async () => {
                if (!(await confirm("全部跟随默认？", "这个群单独设置的内容会被清除，黑名单和宵禁保留。", "恢复"))) return;
                await act("group/reset", "已恢复为跟随默认", () => {
                  info.own = [];
                  // 等待期间可能已经切到别的群
                  if (state.group === id) show(id);
                  else drawList();
                });
              },
            })
          : "",
        info.joined && state.listed && platform().caps.includes("leave")
          ? button("退群", {
              iconName: "exit",
              small: true,
              kind: "text-danger",
              onclick: async () => {
                if (!(await confirm("让机器人退出这个群？", `机器人会退出「${info.name || info.id}」，这个群的设置会保留。`, "退群", true))) return;
                await act("account/leave", "已退出", () => {
                  info.joined = false;
                  drawMetrics();
                  drawList();
                  if (state.group === id) show(id);
                });
              },
            })
          : "",
        info.joined
          ? ""
          : button("删除数据", {
              iconName: "trash",
              small: true,
              kind: "text-danger",
              onclick: async () => {
                if (!(await confirm("删除这个群的数据？", "设置、黑名单和宵禁都会删除，不能恢复。", "删除", true))) return;
                await act("group/delete", "已删除", () => {
                  state.groups = state.groups.filter((g) => g.id !== id);
                  if (state.group === id) state.group = "";
                  drawMetrics();
                  drawList();
                  drawDetail();
                });
              },
            }),
      );
    }

    function sync(saved) {
      info.own = Object.keys(saved.sections).filter((name) => saved.sections[name].own);
      info.curfew = Boolean(saved.curfew);
      if (state.view !== "groups") return;
      drawMetrics();
      drawList();
      if (state.group === id) drawActions();
    }

    async function act(path, message, done) {
      try {
        await api(path, { platform_id: state.platform, group_id: id });
        toast(message);
        done();
      } catch (error) {
        toast(error.message, "error");
      }
    }
  }

  async function close() {
    if (!(await canLeave())) return;
    ticket += 1;
    state.group = "";
    drawList();
    drawDetail();
  }

  return load();
}

function avatar(group, size = 34) {
  const letter = h("span", { class: "avatar", style: `width:${size}px;height:${size}px` }, (group.name || group.id).trim().slice(0, 1).toUpperCase());
  if (group.avatar) {
    const img = h("img", { src: group.avatar, alt: "", loading: "lazy", referrerpolicy: "no-referrer", onerror: () => img.remove() });
    letter.append(img);
  }
  return letter;
}

// ---------- 好友与申请 ----------

const REQUEST_KINDS = { join: "进群申请", friend: "好友申请", invite: "群邀请" };

function renderAccount() {
  if (!state.meta.platforms.length) return noPlatform();
  const body = h("div", {});
  $("view").append(platformBar(load), body);
  $("page-actions").append(
    button("刷新", {
      iconName: "refresh",
      onclick: async (event) => {
        if (await canLeave()) await busy(event.target.closest("button"), load);
      },
    }),
  );

  async function load() {
    ticket += 1;
    const mine = ticket;
    const tab = editor?.tab;
    const pid = state.platform;
    editor = null;
    body.replaceChildren(loading());
    try {
      const result = await api("account", { platform_id: pid });
      if (mine !== ticket) return;
      editor = makeEditor(body, undefined, { tabs: ACCOUNT_TABS, panels: { requests: drawRequests, friends: drawFriends } });
      if (tab) editor.tab = tab;
      editor.show(platform(), result);
    } catch (error) {
      if (mine === ticket) body.replaceChildren(h("section", { class: "card" }, empty(error.message)));
    }
  }

  function drawRequests(root, detail) {
    const pid = detail.platform_id;
    const online = platform().online;
    const act = async (btn, item, action, text = "") => {
      await busy(btn, async () => {
        try {
          const { message, requests, blocked } = await api("account/request", { platform_id: pid, flag: item.flag, action, text });
          toast(message, /失败|处理过/.test(message) ? "error" : "success");
          detail.requests = requests;
          // 黑名单页有没保存的修改时不覆盖，保存时以填写的为准
          if (action !== "refuse" && editor?.detail === detail && !editor.changed.some((name) => name.startsWith("block_"))) {
            detail.blocked = blocked;
            ["block_users", "block_groups"].forEach((name) => editor.resetDraft(name));
          }
          if (root.isConnected) draw();
        } catch (error) {
          toast(error.message, "error");
        }
      });
    };
    const ask = async (title, hint, label, kind) => {
      const input = h("input", { class: "input", type: "text", maxlength: 100, placeholder: hint, "aria-label": title });
      input.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !event.isComposing) input.closest(".dialog").querySelector(".dialog-actions .btn:last-child").click();
      });
      return dialog({
        title,
        body: input,
        actions: [
          { label: "取消", value: null },
          { label, value: () => input.value.trim(), kind },
        ],
      });
    };
    const draw = () => {
      if (!detail.requests.length) return root.replaceChildren(empty("没有待处理的申请"));
      return root.replaceChildren(
        ...detail.requests.map((item) => {
          const who = `${item.nickname || "未知昵称"}（${item.user_id}）`;
          const where = item.group_id && `${item.group_name || "群"}（${item.group_id}）`;
          const approve = button("批准", {
            kind: "tonal",
            small: true,
            disabled: !online,
            onclick: async () => {
              let remark = "";
              if (item.kind === "friend") remark = await ask("同意好友申请", "好友备注，可以不写", "同意", "primary");
              if (remark !== null) await act(approve, item, "approve", remark);
            },
          });
          const refuse = button("驳回", {
            small: true,
            disabled: !online,
            onclick: async () => {
              // 好友申请的接口不支持附带理由
              const reason = item.kind === "friend" ? "" : await ask("驳回申请", "理由，可以不写", "驳回", "primary");
              if (reason !== null) await act(refuse, item, "refuse", reason);
            },
          });
          const reject = button("拉黑", {
            small: true,
            kind: "text-danger",
            disabled: !online,
            onclick: async () => {
              const target = item.kind === "invite" ? `群 ${where}` : who;
              const effect = { join: "以后申请进这个群会自动驳回", friend: "以后加好友、拉机器人进群会自动拒绝", invite: "以后邀请机器人进这个群会自动拒绝" }[item.kind];
              if (await confirm("拒绝并拉黑？", `会拉黑 ${target}，${effect}。`, "拉黑", true)) await act(reject, item, "reject");
            },
          });
          return h(
            "div",
            { class: "contact-item" },
            h(
              "div",
              { class: "contact-copy" },
              h("div", { class: "config-title" }, h("span", { class: "badge" }, REQUEST_KINDS[item.kind]), who),
              h("div", { class: "config-hint" }, [where, item.comment && `验证信息：${item.comment}`, new Date(item.time * 1000).toLocaleString("zh-CN", { hour12: false })].filter(Boolean).join(" · ")),
            ),
            h("div", { class: "contact-actions" }, approve, refuse, reject),
          );
        }),
      );
    };
    draw();
  }

  async function drawFriends(root, detail) {
    const pid = detail.platform_id;
    const request = (path, extra) => api(path, { platform_id: pid, ...extra });
    root.replaceChildren(loading());
    let friends;
    try {
      ({ friends } = await request("account/friends"));
    } catch (error) {
      root.replaceChildren(empty(error.message));
      return;
    }
    const list = h("div", { class: "contact-list" });
    const count = h("span", { class: "muted" });
    const search = h("input", { type: "search", placeholder: "搜索昵称或账号", "aria-label": "搜索好友", oninput: () => draw() });
    const draw = () => {
      const query = search.value.trim().toLowerCase();
      const rows = friends.filter((f) => !query || f.name.toLowerCase().includes(query) || f.id.toLowerCase().includes(query));
      count.textContent = `共 ${friends.length} 个好友`;
      list.replaceChildren(
        ...(rows.length
          ? rows.map((friend) => {
              const remove = button("", {
                iconName: "trash",
                title: `删除好友 ${friend.name || friend.id}`,
                small: true,
                kind: "text-danger",
                onclick: async () => {
                  if (!(await confirm("删除这个好友？", `会从机器人的好友里删除 ${friend.name || "未命名"}（${friend.id}）。`, "删除", true))) return;
                  await busy(remove, async () => {
                    try {
                      await request("account/friend/delete", { user_id: friend.id });
                      friends = friends.filter((f) => f !== friend);
                      toast("已删除");
                      draw();
                    } catch (error) {
                      toast(error.message, "error");
                    }
                  });
                },
              });
              return h(
                "div",
                { class: "contact-item" },
                avatar(friend),
                h("div", { class: "contact-copy" }, h("div", { class: "group-name" }, friend.name || friend.id), h("div", { class: "group-sub" }, friend.id)),
                remove,
              );
            })
          : [empty(friends.length ? "没有符合条件的好友" : "还没有好友")]),
      );
    };
    root.replaceChildren(h("div", { class: "contact-head" }, h("label", { class: "search" }, icon("search", 16), search), count), list);
    draw();
  }

  return load();
}

// ---------- 默认配置 ----------

function renderDefaults() {
  if (!state.meta.platforms.length) return noPlatform();
  const body = h("div", {});
  $("view").append(platformBar(load), body);
  const others = () => state.meta.platforms.filter((p) => p.id !== state.platform);
  $("page-actions").append(
    button("所有群跟随默认", {
      iconName: "undo",
      title: "清除这个平台所有群单独设置的内容",
      onclick: async () => {
        if (!(await confirm("所有群跟随默认？", `「${state.platform}」所有群单独设置的内容都会清除，改用这里的默认配置。黑名单和宵禁保留。`, "全部恢复", true))) return;
        try {
          await api("default/reset-groups", { platform_id: state.platform });
          toast("所有群已恢复跟随默认");
        } catch (error) {
          toast(error.message, "error");
        }
      },
    }),
  );
  if (state.meta.platforms.length > 1) {
    $("page-actions").append(
      button("从其他平台复制", {
        iconName: "copy",
        onclick: async () => {
          let source = others()[0].id;
          const ok = await dialog({
            title: "复制默认配置",
            body: [
              h("p", {}, `把选中平台的默认配置复制到「${state.platform}」，原来的会被覆盖。黑名单不会复制。`),
              select(
                others().map((p) => ({ value: p.id, label: p.name && p.id !== p.name ? `${p.id}（${p.label}）` : p.label })),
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
        },
      }),
    );
  }

  async function load() {
    ticket += 1;
    const mine = ticket;
    const tab = editor?.tab;
    editor = null;
    body.replaceChildren(loading());
    try {
      const result = await api("group", { platform_id: state.platform, group_id: "" });
      if (mine !== ticket) return;
      editor = makeEditor(body);
      if (tab) editor.tab = tab;
      editor.show(platform(), result);
    } catch (error) {
      if (mine === ticket) body.replaceChildren(h("section", { class: "card" }, empty(error.message)));
    }
  }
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
