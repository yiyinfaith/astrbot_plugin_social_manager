// 价格管理：模型价格、沙盒价格、卡密、账户和记录

import { busy, button, confirm, dialog, empty, failed, h, icon, loading, number, row, select, toast } from "./ui.js?v=1.0.10-7";
import { sandboxPrices } from "./cua.js?v=1.0.10-7";
import { GUIDE, INTRO } from "./price-guide.js?v=1.0.10-7";

const TABS = { models: "模型价格", sandbox: "沙盒价格", cards: "卡密", accounts: "账户", log: "充值记录", usage: "用量记录" };
// 各种模型能拿到的用量：对话有 token，语音转文字和 Agent 执行器只知道次数，其他的有字数和条数
const CHAT = "chat_completion";
const AGENT = "agent";
const COUNTED = ["decision", "text_to_speech", "embedding", "rerank"];
const KIND_LABELS = { balance: "余额", days: "天数" };
const LOG_LABELS = { card: "充值", day: "按天扣费", admin: "管理员调整", refund: "沙盒退款" };

const CHAT_EXAMPLES = [
  ["按 Token", 'tier("base", p * 2 + c * 8)'],
  ["缓存便宜些", 'tier("base", p * 2 + cr * 0.2 + c * 8)'],
  ["按次", "fixed(0.01)"],
  ["长对话加价", 'len <= 32000 ? tier("short", p * 2 + c * 8) : tier("long", p * 4 + c * 16)'],
  ["夜间半价", 'hour("Asia/Shanghai") < 8 ? tier("night", p * 1 + c * 4) : tier("day", p * 2 + c * 8)'],
  ["每天前 20 次免费", 'day_calls < 20 ? fixed(0) : tier("base", p * 2 + c * 8)'],
];
const OTHER_EXAMPLES = [
  ["按次", "fixed(0.001)"],
  ["每天前 100 次免费", "day_calls < 100 ? fixed(0) : fixed(0.001)"],
];
const COUNTED_EXAMPLES = [
  ["按字数", "characters / 1000 * 0.1"],
  ["按条数", "items * 0.001"],
];

const pad = (value) => String(value).padStart(2, "0");
export const stamp = (seconds) => {
  const d = new Date(seconds * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
};

export function expiryText(expires) {
  if (!expires) return "没有有效期";
  const left = expires - Date.now() / 1000;
  if (left <= 0) return `已到期（${stamp(expires)}）`;
  return `有效期到 ${stamp(expires)}，还剩 ${left >= 86400 ? `${Math.floor(left / 86400)} 天` : `${Math.ceil(left / 3600)} 小时`}`;
}

/** 修改余额和有效期，返回改好后的内容；取消时返回 null。 */
export async function editWallet(api, account, wallet) {
  const amount = h("input", { class: "input", type: "text", inputmode: "decimal", maxlength: 20, "aria-label": "余额" });
  amount.value = wallet.balance;
  const until = h("input", { class: "input", type: "text", maxlength: 16, placeholder: "2026-12-31 23:59，留空则没有", "aria-label": "有效期到" });
  const note = h("input", { class: "input", type: "text", maxlength: 50, placeholder: "选填，会显示在充值记录里", "aria-label": "备注" });
  const before = wallet.expires_at ? stamp(wallet.expires_at) : "";
  until.value = before;
  const parse = () => {
    const text = until.value.trim();
    if (text === before) return wallet.expires_at;
    if (!text) return 0;
    const m = text.match(/^(\d{4})-(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?$/);
    const date = m && new Date(m[1], m[2] - 1, m[3], m[4] ?? 23, m[5] ?? 59);
    // 2 月 30 日之类会被自动进位，不接受
    if (!date || date.getDate() !== Number(m[3]) || date.getMonth() !== m[2] - 1 || (m[4] ?? 0) > 23 || (m[5] ?? 0) > 59) return null;
    return Math.floor(date / 1000);
  };
  const extend = (days) => {
    const base = Math.max(parse() || 0, Math.floor(Date.now() / 1000));
    until.value = stamp(base + days * 86400);
  };
  const field = (label, ...control) => h("div", { class: "field" }, h("span", { class: "config-title" }, label), ...control);
  const body = [
    field("余额", amount),
    field(
      "有效期到",
      until,
      h(
        "div",
        { class: "chips" },
        [1, 7, 30, 365].map((days) => h("button", { type: "button", class: "chip", onclick: () => extend(days) }, `加 ${days} 天`)),
        h("button", { type: "button", class: "chip", onclick: () => (until.value = "") }, "清空"),
      ),
    ),
    field("备注", note),
  ];
  for (;;) {
    const ok = await dialog({ title: "修改余额和有效期", body, actions: [{ label: "取消", value: false }, { label: "保存", value: true, kind: "primary" }] });
    if (!ok) return null;
    const expires = parse();
    if (expires === null) {
      toast("有效期应写成 2026-12-31 23:59", "error");
      continue;
    }
    const changes = {};
    if (amount.value.trim() !== wallet.balance) changes.balance = amount.value.trim();
    if (expires !== wallet.expires_at) changes.expires_at = expires;
    if (!Object.keys(changes).length) return null;
    try {
      const result = await api("billing/account", { ...account, ...changes, note: note.value });
      toast("已保存");
      return result.wallet;
    } catch (error) {
      toast(error.message, "error");
    }
  }
}

async function copyText(text, done) {
  let ok = false;
  try {
    await navigator.clipboard.writeText(text);
    ok = true;
  } catch {
    // 插件页面在沙箱里，剪贴板接口可能被禁用，退回选中复制
    const area = h("textarea", { class: "sr-only" });
    area.value = text;
    (document.querySelector(".overlay:last-of-type .dialog") ?? document.body).append(area);
    area.select();
    ok = document.execCommand("copy");
    area.remove();
  }
  toast(ok ? done : "浏览器不允许复制，请手动选中复制", ok ? "success" : "error");
}

const who = (item) => `${item.chat ? "私聊" : "群"} ${item.name ? `${item.name}（${item.id}）` : item.id}`;

/** ctx：root 挂载点，api，canLeave，platforms，platform()，platformBar(onchange)，watch(返回未保存内容的函数)，settings（全局设置：saved、save、watch） */
export function renderBilling(ctx) {
  const { root, api } = ctx;
  let tab = "models";
  // 切换页签或重新加载后，之前请求的结果不再画上去
  let ticket = 0;
  const bar = h("div", { class: "scope-bar" });
  const view = h("div", { class: "cards" });
  root.append(bar, view);

  const drawBar = () =>
    bar.replaceChildren(
      h(
        "div",
        { class: "segmented", role: "group", "aria-label": "价格管理的内容" },
        Object.entries(TABS).map(([key, label]) =>
          h(
            "button",
            {
              type: "button",
              class: key === tab ? "active" : "",
              "aria-pressed": String(key === tab),
              onclick: async () => {
                if (key === tab || !(await ctx.canLeave())) return;
                tab = key;
                drawBar();
                open();
              },
            },
            label,
          ),
        ),
      ),
    );

  const open = () => {
    ticket += 1;
    ctx.watch(() => "");
    ({ models, sandbox: () => sandboxPrices(view, ctx.settings), cards, accounts, log: () => records("log"), usage: () => records("usage") })[tab]();
  };

  /** 加载数据；失败时显示原因，已经切走时返回 null。 */
  async function load(holder, path, body) {
    ticket += 1;
    const mine = ticket;
    try {
      const result = await api(path, body);
      return mine === ticket ? result : null;
    } catch (error) {
      if (mine === ticket) holder.replaceChildren(h("section", { class: "card" }, failed(error, open)));
      return null;
    }
  }

  const head = (title, desc, ...actions) => h("header", { class: "card-head" }, h("div", {}, h("h3", {}, title), h("p", {}, desc)), actions.length ? h("div", { class: "inline" }, actions) : null);

  // ---------- 模型价格 ----------

  async function models() {
    view.replaceChildren(loading());
    const result = await load(view, "billing/models", {});
    if (!result) return;
    const drafts = new Map();
    const opened = new Set();
    let query = "";
    ctx.watch(() => (result.models.some((m) => drafts.has(m.id) && drafts.get(m.id) !== m.expression) ? "模型价格" : ""));
    const list = h("div", { class: "card-body" });
    const search = h("input", {
      type: "search",
      placeholder: "搜索模型",
      "aria-label": "搜索模型",
      oninput: () => {
        query = search.value.trim().toLowerCase();
        draw();
      },
    });
    const draw = () => {
      const rows = result.models.filter((m) => `${m.id} ${m.model}`.toLowerCase().includes(query));
      list.replaceChildren(...(rows.length ? rows.map(item) : [empty(result.models.length ? "没有符合条件的模型" : "AstrBot 的「模型提供商」里还没有模型")]));
    };

    function item(model) {
      const el = h("div", { class: "price-item" });
      const redraw = () => {
        const on = opened.has(model.id);
        const toggleOpen = () => {
          if (on) opened.delete(model.id);
          else opened.add(model.id);
          redraw();
        };
        el.classList.toggle("open", on);
        el.replaceChildren(
          h(
            "button",
            { type: "button", class: "price-head", "aria-expanded": String(on), onclick: toggleOpen },
            h("span", { class: "group-copy" }, h("span", { class: "group-name" }, model.kind === AGENT ? model.model : model.id), h("span", { class: "group-sub" }, [model.label, model.kind === AGENT ? "只能按次收费" : model.model !== model.id && model.model].filter(Boolean).join(" · "))),
            h("span", { class: `price-text${model.expression ? "" : " none"}`, title: model.expression }, model.expression ? model.price.summary : "没有定价，免费"),
            icon("chevron", 16),
          ),
          on ? editor(model, redraw) : "",
        );
      };
      redraw();
      return el;
    }

    function editor(model, redraw) {
      const chat = model.kind === CHAT;
      const sample = chat ? { input: 10000, cached: 0, output: 1000 } : { characters: 1000, items: 1 };
      const area = h("textarea", { class: "input code", rows: 3, maxlength: 6000, spellcheck: "false", placeholder: "留空则这个模型免费", "aria-label": `${model.id} 的价格表达式` });
      area.value = drafts.get(model.id) ?? model.expression;
      const output = h("span", { class: "price-result", role: "status" });
      const parsed = h("div", { class: "price-parsed" });
      /** 把表达式翻译成单价表，只有一档时不用列条件。 */
      const explain = (price) => {
        const tiers = price && price.rows.length > 1;
        const skip = tiers ? 0 : 1;
        parsed.replaceChildren(
          ...[
            price?.rows.length && table(["适用条件", ...price.columns].slice(skip), price.rows.map((x) => x.slice(skip))),
            price?.notes.map((x) => h("p", { class: "muted" }, x)),
          ]
            .flat()
            .filter(Boolean),
        );
        parsed.hidden = !parsed.childElementCount;
      };
      explain(model.expression && area.value === model.expression ? model.price : null);
      let timer = 0;
      let round = 0;
      const changed = () => area.value.trim() !== model.expression;
      const sync = () => {
        drafts.set(model.id, area.value.trim());
        save.disabled = cancel.disabled = !changed();
      };
      const trial = async () => {
        round += 1;
        const mine = round;
        const expression = area.value.trim();
        output.classList.remove("bad");
        if (!expression) {
          output.textContent = "免费";
          explain(null);
          return;
        }
        if (Object.values(sample).includes(null)) {
          output.textContent = "试算的用量格式错误";
          output.classList.add("bad");
          return;
        }
        try {
          const { cost, price } = await api("billing/price", { id: model.id, expression, sample });
          if (mine !== round) return;
          output.textContent = `收 ${cost}`;
          explain(price);
        } catch (error) {
          if (mine !== round) return;
          output.textContent = error.message;
          output.classList.add("bad");
          explain(null);
        }
      };
      const later = () => {
        sync();
        clearTimeout(timer);
        timer = setTimeout(trial, 350);
      };
      area.addEventListener("input", later);
      const field = (key, label) =>
        h(
          "label",
          { class: "inline" },
          label,
          number(
            sample[key],
            (value) => {
              sample[key] = value === null ? null : Math.round(value);
              later();
            },
            { max: 1e9, label: `试算：${label}`, width: 110 },
          ),
        );
      const save = button("保存", {
        kind: "primary",
        onclick: () =>
          busy(save, async () => {
            try {
              const { expression, price } = await api("billing/price", { id: model.id, expression: area.value, sample: {}, save: true });
              toast(expression ? "已保存" : "已改为免费");
              Object.assign(model, { expression, price });
              drafts.delete(model.id);
              if (!model.loaded && !expression) {
                result.models.splice(result.models.indexOf(model), 1);
                draw();
              } else redraw();
            } catch (error) {
              toast(error.message, "error");
            }
          }).then(() => save.isConnected && sync()),
      });
      const cancel = button("撤销", {
        onclick: () => {
          area.value = model.expression;
          later();
        },
      });
      const examples = chat ? CHAT_EXAMPLES : [...OTHER_EXAMPLES, ...(COUNTED.includes(model.kind) ? COUNTED_EXAMPLES : [])];
      sync();
      trial();
      return h(
        "div",
        { class: "price-body" },
        !model.loaded && h("p", { class: "notice" }, "这个模型已经停用或删除。清空价格并保存后，它会从这里消失。"),
        area,
        h(
          "div",
          { class: "chips" },
          h("span", { class: "muted" }, "点击填入："),
          examples.map(([label, source]) =>
            h(
              "button",
              {
                type: "button",
                class: "chip",
                title: source,
                onclick: () => {
                  area.value = source;
                  later();
                },
              },
              label,
            ),
          ),
        ),
        parsed,
        h(
          "div",
          { class: "trial" },
          h("span", { class: "muted" }, "试算"),
          chat ? [field("input", "输入"), field("cached", "其中缓存"), field("output", "输出")] : COUNTED.includes(model.kind) ? [field("characters", "字数"), field("items", "条数")] : h("span", {}, "调用一次"),
          output,
          h("span", { class: "spacer" }),
          h("span", { class: "inline" }, cancel, save),
        ),
      );
    }

    draw();
    view.replaceChildren(
      ...[
        !result.in_use && h("p", { class: "notice" }, "现在所有会话都是免费的。在「默认配置」或单个群、私聊的「收费」里选「按用量」后，这里的价格才会生效。"),
        h(
          "section",
          { class: "card" },
          head(
            "模型价格",
            [
              "AstrBot「模型提供商」里的模型，按所用模型的价格乘以会话的倍率收费，包括其他插件的调用；插件自行配置的模型不在收费范围内",
              h("br"),
              "模型价格用表达式设置，填好后会自动翻译成文字，语法参考",
              h("button", { type: "button", class: "link", onclick: guide }, "价格表达式语法"),
            ],
            button("价格表达式语法", { iconName: "info", onclick: guide }),
          ),
          result.models.length > 8 && h("div", { class: "card-tools" }, h("label", { class: "search" }, icon("search", 16), search)),
          list,
        ),
      ].filter(Boolean),
    );
  }

  /** 语法说明：分成几页，每一条都有含义和例子。 */
  function guide() {
    const pages = h("div", { class: "guide-page" });
    const tabs = h("div", { class: "segmented", role: "group", "aria-label": "语法说明的内容" });
    const example = ([title, source, text]) =>
      h(
        "section",
        { class: "guide-example" },
        h("div", { class: "guide-title" }, h("h4", {}, title), button("复制", { iconName: "copy", small: true, onclick: () => copyText(source, "已复制") })),
        h("pre", {}, source),
        h("p", {}, text),
      );
    const item = ([name, text, sample]) => h("div", { class: "guide-item" }, h("code", {}, name), h("div", {}, h("p", {}, text), sample && h("p", { class: "guide-sample" }, "例：", h("code", {}, sample))));
    const show = (page) => {
      tabs.replaceChildren(...GUIDE.map((x) => h("button", { type: "button", class: x === page ? "active" : "", "aria-pressed": String(x === page), onclick: () => show(x) }, x.label)));
      pages.replaceChildren(...(page.examples ? page.examples.map(example) : page.groups.map(([title, desc, rows]) => h("section", {}, h("h4", {}, title), desc && h("p", { class: "muted" }, desc), rows.map(item)))));
      pages.scrollTop = 0;
    };
    show(GUIDE[0]);
    dialog({
      title: "价格表达式语法",
      width: 780,
      body: h("div", { class: "guide" }, h("ul", {}, INTRO.map((x) => h("li", {}, x))), h("div", { class: "guide-tabs" }, tabs), pages),
      actions: [{ label: "关闭", value: null }],
    });
  }

  // ---------- 卡密 ----------

  function cards() {
    const filter = { state: "unused", query: "", page: 1 };
    const picked = new Set();
    const list = h("div", { class: "card-body" }, loading());
    const remove = button("删除选中", { iconName: "trash", kind: "text-danger", small: true, onclick: () => busy(remove, removeCards).then(sync) });
    const copy = button("复制选中", { iconName: "copy", small: true, onclick: () => copyText([...picked].join("\n"), `已复制 ${picked.size} 张`) });
    const sync = () => {
      remove.disabled = copy.disabled = !picked.size;
    };

    async function removeCards() {
      if (!(await confirm("删除选中的卡密？", `会删除 ${picked.size} 张，已发出的卡密也会失效；已使用的不会删除。`, "删除", true))) return;
      try {
        const { deleted } = await api("billing/cards/delete", { codes: [...picked] });
        toast(`已删除 ${deleted} 张`);
        picked.clear();
        await draw();
      } catch (error) {
        toast(error.message, "error");
      }
    }

    async function draw() {
      const result = await load(list, "billing/cards", filter);
      if (!result) return;
      if (!result.cards.length && filter.page > 1) {
        filter.page -= 1;
        await draw();
        return;
      }
      sync();
      const usable = result.cards.filter((c) => !c.used_at);
      const all = h("input", {
        type: "checkbox",
        "aria-label": "选中本页",
        onchange: () => {
          for (const c of usable) all.checked ? picked.add(c.code) : picked.delete(c.code);
          for (const box of list.querySelectorAll("tbody input")) box.checked = all.checked;
          sync();
        },
      });
      const tick = (card) => {
        const box = h("input", {
          type: "checkbox",
          "aria-label": `选中 ${card.code}`,
          onchange: () => {
            box.checked ? picked.add(card.code) : picked.delete(card.code);
            sync();
          },
        });
        box.checked = picked.has(card.code);
        return box;
      };
      list.replaceChildren(
        result.cards.length
          ? table(
              [usable.length ? all : "", "卡密", "面额", "备注", filter.state === "unused" ? "生成时间" : "使用情况"],
              result.cards.map((c) => [
                c.used_at ? "" : tick(c),
                h("button", { type: "button", class: "code-text", title: "点击复制", onclick: () => copyText(c.code, "已复制") }, c.code),
                c.kind === "days" ? `${c.value} 天` : `余额 ${c.value}`,
                c.note,
                c.used_at ? `${stamp(c.used_at)}，${c.user_id} 充给${who(c.by)}` : filter.state === "unused" ? stamp(c.created_at) : "没用过",
              ]),
            )
          : empty(filter.query ? "没有符合条件的卡密" : "还没有卡密"),
        pager(result, filter, draw),
      );
    }

    const status = select(
      [
        { value: "unused", label: "没用过的" },
        { value: "used", label: "用过的" },
        { value: "all", label: "全部" },
      ],
      filter.state,
      (value) => {
        Object.assign(filter, { state: value, page: 1 });
        picked.clear();
        draw();
      },
      { label: "卡密状态", small: true, width: 120 },
    );
    view.replaceChildren(
      h(
        "section",
        { class: "card" },
        head("卡密", "在群里或私聊发送「bot充值 卡密」使用，每张只能用一次", button("生成卡密", { iconName: "plus", kind: "primary", onclick: () => createCards(() => draw()) })),
        h("div", { class: "card-tools" }, finder("搜索卡密、备注、群号或账号", filter, draw), status, copy, remove),
        list,
      ),
    );
    draw();
  }

  async function createCards(done) {
    const form = { kind: "balance", value: 10, count: 1, note: "" };
    const value = h("span", {});
    const drawValue = () => {
      const days = form.kind === "days";
      const set = (next) => {
        form.value = next;
      };
      value.replaceChildren(number(form.value, set, { min: days ? 1 : 0.01, max: days ? 3650 : 1e9, step: days ? 1 : 0.01, label: "面额", suffix: days ? "天" : "", width: 150 }));
    };
    const kind = select(
      Object.entries(KIND_LABELS).map(([key, label]) => ({ value: key, label })),
      form.kind,
      (next) => {
        Object.assign(form, { kind: next, value: next === "days" ? 30 : 10 });
        drawValue();
      },
      { label: "种类" },
    );
    const note = h("input", { class: "input", type: "text", maxlength: 50, placeholder: "选填，只在这个页面显示", "aria-label": "备注", oninput: () => (form.note = note.value) });
    drawValue();
    const body = [
      row("种类", "余额卡加余额；天数卡延长有效期，有效期内不按用量扣", h("div", { style: "width:110px" }, kind)),
      row("面额", null, value),
      row("张数", null, number(form.count, (next) => (form.count = next), { min: 1, max: 100, label: "张数", suffix: "张", width: 150 })),
      note,
    ];
    let codes = null;
    while (!codes) {
      const ok = await dialog({ title: "生成卡密", body, actions: [{ label: "取消", value: false }, { label: "生成", value: true, kind: "primary" }] });
      if (!ok) return;
      if (form.value === null || form.count === null) {
        toast("面额或张数格式错误", "error");
        continue;
      }
      try {
        codes = (await api("billing/cards/create", form)).codes;
      } catch (error) {
        toast(error.message, "error");
      }
    }
    done();
    const text = h("textarea", { class: "input code", rows: Math.min(12, codes.length + 1), readonly: true, "aria-label": "新卡密" });
    text.value = codes.join("\n");
    await dialog({
      title: `已生成 ${codes.length} 张`,
      width: 520,
      body: [text, h("div", { class: "inline" }, button("全部复制", { iconName: "copy", kind: "tonal", onclick: () => copyText(text.value, "已复制") }))],
      actions: [{ label: "完成", value: null, kind: "primary" }],
    });
  }

  // ---------- 账户 ----------

  function accounts() {
    if (!ctx.platforms.length) {
      view.replaceChildren(h("section", { class: "card" }, empty("还没有启用任何消息平台")));
      return;
    }
    const list = h("div", { class: "card-body" });
    let query = "";
    let rows = [];
    const draw = () => {
      const shown = rows.filter((a) => `${a.name} ${a.id}`.toLowerCase().includes(query));
      list.replaceChildren(
        shown.length
          ? table(
              ["会话", "收费方式", "余额", "有效期", "状态", ""],
              shown.map((a) => [
                who(a),
                a.mode === "按用量" && a.rate !== 1 ? `按用量，${a.rate} 倍` : a.mode,
                h("span", { class: a.balance.startsWith("-") ? "bad" : "" }, a.balance),
                expiryText(a.expires_at),
                a.mode === "免费" ? "不收费" : a.stopped ? h("span", { class: "badge warn" }, "不能用") : "正常",
                button("修改", {
                  small: true,
                  onclick: async () => {
                    const wallet = await editWallet(api, { platform_id: a.platform_id, id: a.id, chat: a.chat }, { balance: a.balance, expires_at: a.expires_at });
                    if (wallet) refresh();
                  },
                }),
              ]),
            )
          : empty(rows.length ? "没有符合条件的会话" : "这个平台还没有收费的会话；开启收费或充值过的群和私聊会显示在这里"),
      );
    };
    const refresh = async () => {
      const result = await load(list, "billing/accounts", { platform_id: ctx.platform() });
      if (!result) return;
      rows = result.accounts;
      draw();
    };
    const search = h("input", {
      type: "search",
      placeholder: "搜索名称、群号或账号",
      "aria-label": "搜索账户",
      oninput: () => {
        query = search.value.trim().toLowerCase();
        draw();
      },
    });
    const start = () => {
      list.replaceChildren(loading());
      refresh();
    };
    view.replaceChildren(
      ctx.platformBar(start),
      h("section", { class: "card" }, head("账户", "一个群一个账户，私聊每人一个；没列出来的可以在「群聊管理」「私聊管理」的「收费」里改余额"), h("div", { class: "card-tools" }, h("label", { class: "search" }, icon("search", 16), search)), list),
    );
    start();
  }

  // ---------- 记录 ----------

  const signed = (value, unit = "") => (Number(value) ? `${Number(value) > 0 ? "+" : ""}${value}${unit}` : "");

  const RECORDS = {
    log: {
      desc: "充值、按天扣费、退款和管理员调整；按用量的扣费在「用量记录」里",
      none: "还没有充值和调整",
      head: ["时间", "会话", "类型", "余额变化", "有效期变化", "之后的余额", "操作者", "备注"],
      row: (x) => [stamp(x.time), who(x), LOG_LABELS[x.kind], signed(x.amount), signed(x.days, " 天"), x.balance, x.user_id, x.note],
    },
    usage: {
      desc: "每个收费会话每天用了哪些模型，以及沙盒的收费；调用者为空的是主对话",
      none: "还没有用量，收费的会话调用模型后会出现在这里",
      head: ["日期", "会话", "模型", "调用者", "次数", "输入", "其中缓存", "输出", "花费"],
      row: (x) => [x.day, who(x), x.provider, x.plugin.replace("astrbot_plugin_", ""), x.calls, x.input, x.cached, x.output, x.cost],
    },
  };

  function records(kind) {
    const spec = RECORDS[kind];
    const filter = { query: "", page: 1 };
    const list = h("div", { class: "card-body" }, loading());
    const draw = async () => {
      const result = await load(list, `billing/${kind}`, filter);
      if (!result) return;
      list.replaceChildren(result.rows.length ? table(spec.head, result.rows.map(spec.row)) : empty(filter.query ? "没有符合条件的记录" : spec.none), pager(result, filter, draw));
    };
    view.replaceChildren(h("section", { class: "card" }, head(TABS[kind], spec.desc), h("div", { class: "card-tools" }, finder("搜索群号或账号", filter, draw)), list));
    draw();
  }

  // ---------- 公共 ----------

  /** 停止输入后再查。 */
  function finder(placeholder, filter, draw) {
    let timer = 0;
    const input = h("input", {
      type: "search",
      placeholder,
      "aria-label": placeholder,
      oninput: () => {
        clearTimeout(timer);
        timer = setTimeout(() => {
          Object.assign(filter, { query: input.value.trim(), page: 1 });
          if (input.isConnected) draw();
        }, 300);
      },
    });
    return h("label", { class: "search" }, icon("search", 16), input);
  }

  function table(titles, rows) {
    return h(
      "div",
      { class: "table-scroll" },
      h("table", { class: "records" }, h("thead", {}, h("tr", {}, titles.map((x) => h("th", { scope: "col" }, x)))), h("tbody", {}, rows.map((cells) => h("tr", {}, cells.map((x) => h("td", {}, x)))))),
    );
  }

  function pager({ total, page_size: size }, filter, draw) {
    const pages = Math.ceil(total / size);
    if (pages <= 1) return "";
    const turn = (step) => () => {
      filter.page += step;
      draw();
    };
    return h(
      "div",
      { class: "pager" },
      button("上一页", { small: true, disabled: filter.page <= 1, onclick: turn(-1) }),
      h("span", { class: "muted" }, `${filter.page} / ${pages}，共 ${total} 条`),
      button("下一页", { small: true, disabled: filter.page >= pages, onclick: turn(1) }),
    );
  }

  drawBar();
  open();
}
