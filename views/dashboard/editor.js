// 分区编辑器：群、私聊的详情和平台默认配置共用同一套卡片

import { editWallet, expiryText } from "./billing.js?v=1.0.8-3";
import { checkStats, comicBody, reportBody, reportsCard, speechCard, statsBody } from "./stats.js?v=1.0.8-3";
import { busy, button, confirm, dialog, duration, empty, h, icon, number, row, select, tags, toast, toggle } from "./ui.js?v=1.0.8-3";

const PLACEHOLDER_LABELS = {
  nickname: "昵称",
  user_id: "账号",
  group_name: "群名",
  group_id: "群号",
  member_count: "群人数",
  operator_name: "操作者",
  operator_id: "操作者账号",
  time: "时间",
};

const GROUP_TABS = [
  { key: "welcome", label: "入群欢迎", cards: ["welcome"] },
  { key: "leave", label: "退群通知", cards: ["leave", "kick"] },
  { key: "join", label: "进群审核", cards: ["join", "blacklist"] },
  { key: "guard", label: "违禁与刷屏", cards: ["guard"] },
  { key: "vote", label: "宵禁与禁言", cards: ["curfew", "vote"] },
  { key: "profile", label: "资料卡与相册", cards: ["profile", "album"] },
  { key: "perms", label: "指令权限", cards: ["perms"] },
  { key: "billing", label: "收费", cards: ["wallet", "billing"] },
];

const CHAT_TABS = [
  { key: "chat", label: "私聊回应", cards: ["chat"] },
  { key: "chat_guard", label: "违禁与刷屏", cards: ["chat_guard"] },
  { key: "chat_perms", label: "指令权限", cards: ["chat_perms"] },
  { key: "billing", label: "收费", cards: ["wallet", "chat_billing"] },
];

// 这些设置属于机器人账号，每个平台一份，不分群和私聊
const ACCOUNT_TABS = [
  { key: "usable", label: "使用名单", cards: ["use_users", "use_groups", "refuse"] },
  { key: "audit", label: "申请审批", cards: ["audit"] },
  { key: "alert", label: "机器人动态", cards: ["alert"] },
  { key: "inspect", label: "抽查", cards: ["inspect"] },
  { key: "blocked", label: "申请名单", cards: ["block_users", "block_groups"] },
];

// 「bot管理」里某一个机器人账号
const BOT_TABS = [
  { key: "bot", label: "资料", cards: ["bot"] },
  { key: "persona", label: "人格", cards: ["persona"] },
  { key: "requests", label: "待处理的申请", cards: ["requests"] },
];

// 「数据统计」里某一个群；前两页只有选中群时才有
const STATS_TABS = [
  { key: "speech", label: "发言数据", cards: ["speech"] },
  { key: "reports", label: "分析报告", cards: ["reports"] },
  { key: "stats", label: "统计设置", cards: ["stats"] },
  { key: "report", label: "分析设置", cards: ["report"] },
  { key: "comic", label: "漫画设置", cards: ["comic"] },
];

const REQUEST_KINDS = { join: "进群申请", friend: "好友申请", invite: "群邀请" };

const KINDS = {
  group: { tabs: GROUP_TABS, follow: "，跟随默认的群都会受影响" },
  chat: { tabs: CHAT_TABS, follow: "，跟随默认的私聊都会受影响" },
  account: { tabs: ACCOUNT_TABS, follow: "" },
  stats: { tabs: STATS_TABS, follow: "，跟随默认的群都会受影响" },
  bot: { tabs: BOT_TABS, follow: "", none: "这个平台没有开放修改机器人资料的接口" },
};

// 满足任意一项能力即可用
const NEEDS = {
  chat: [],
  chat_guard: [],
  chat_perms: [],
  wallet: [],
  billing: [],
  chat_billing: [],
  use_users: [],
  use_groups: [],
  refuse: [],
  audit: ["contact_request"],
  alert: ["bot_events"],
  inspect: ["chat_log"],
  block_users: ["contact_request", "bot_events"],
  block_groups: ["contact_request", "bot_events"],
  welcome: ["events"],
  leave: ["events"],
  kick: ["events"],
  join: ["join_request"],
  blacklist: ["join_request", "kick"],
  guard: ["recall", "mute"],
  curfew: ["whole_mute"],
  vote: ["mute"],
  perms: [],
  profile: ["profile"],
  album: ["album"],
  bot: ["bot_name", "bot_avatar", "bot_signature", "bot_status"],
  persona: ["bot_name", "bot_avatar"],
  requests: ["join_request", "contact_request"],
  speech: [],
  reports: [],
  stats: [],
  report: [],
  comic: [],
};

const CARD_INFO = {
  chat: ["私聊回应", "是否回应对方的私聊；不回应时，其他插件和大模型也收不到消息"],
  chat_guard: ["违禁与刷屏", "命中后不回应这条消息，还可以暂停回应一段时间"],
  chat_perms: ["指令权限", "普通用户在私聊里能用哪些指令"],
  wallet: ["余额和有效期", "群里任何人都能给这个群充值；私聊按人单独计算"],
  billing: ["收费方式", "按群收费，群里所有人共用一个余额；机器人管理员余额不足时仍可使用，用量照常扣除"],
  chat_billing: ["收费方式", "按人收费，和群里的余额分开；机器人管理员余额不足时仍可使用，用量照常扣除"],
  use_users: ["用户名单", "哪些人能用机器人；机器人管理员和审批员不受限制"],
  use_groups: ["群名单", "哪些群能用机器人；不能用时聊天、指令、欢迎和进群审核都会停"],
  refuse: ["不能用时的提示", "有人私聊、@ 机器人或发指令时才提示"],
  audit: ["申请审批", "收到好友申请或群邀请时的处理方式；申请名单不放行的始终拒绝"],
  alert: ["机器人动态", "机器人进群、被踢、被禁言、管理员身份变化时通知审批员，也可以按规则自动退群"],
  inspect: ["抽查聊天记录", "「抽查」指令和进新群后的自动抽查"],
  block_users: ["用户名单", "谁能加机器人好友、邀请机器人进群；与各群的进群黑名单相互独立"],
  block_groups: ["群名单", "机器人能被邀请进哪些群；不放行的会拒绝邀请，直接被拉进去时自动退出"],
  welcome: ["入群欢迎", "新成员进群时发送"],
  leave: ["主动退群", "成员自己退出时发送"],
  kick: ["被踢出群", "成员被管理员移出时发送"],
  join: ["进群审核", "收到进群申请时自动判断，判断不了的发通知等人处理"],
  blacklist: ["进群黑名单", "名单里的人申请进群会被直接拒绝；没有申请环节的平台会在进群后移出"],
  guard: ["违禁与刷屏", "对成员的发言生效，管理员不受限制"],
  curfew: ["宵禁", "每天在这段时间全体禁言，到点自动解除，可以跨天；群里发「开启宵禁」「关闭宵禁」可以立即开始或解除"],
  vote: ["禁言", "「禁言」指令不写时长时的随机范围"],
  perms: ["指令权限", "使用每条指令所需的最低身份"],
  profile: ["资料卡片", "「盒」指令、进退群展示和大模型查资料都用这里的设置"],
  album: ["群相册", "「上传群相册」指令的设置"],
  bot: ["机器人资料", "只提交改过的项；QQ 对昵称和头像的修改次数有限制"],
  persona: ["人格资料", "为每个人格设置昵称和头像，这个平台的所有机器人共用"],
  requests: ["待处理的申请", "这个机器人收到的进群申请、好友申请和群邀请，包括被 QQ 拦下的"],
  speech: ["发言数据", "和群里「发言榜」指令的数据一致"],
  reports: ["分析报告", "用大模型总结最近的群聊，每个群保留最近 60 份"],
  stats: ["发言统计", "「发言榜」「查看发言」「发言里程碑」指令的设置"],
  report: ["群分析", "「群分析」指令和定时报告的设置"],
  comic: ["群漫画", "「群漫画」指令的设置：把最近的话题改编成分镜，再用 AIGen 画出来"],
};

// 卡片 -> 后端的名单名称
const BLOCKED = { block_users: "users", block_groups: "groups", use_users: "use_users", use_groups: "use_groups" };

// 没有要保存的内容，或者有自己的按钮
const PLAIN = ["requests", "wallet", "speech", "reports"];

// 黑白名单切换的说明：[标题, 说明, 名单标题]
const LIST_MODES = {
  block_users: {
    black: ["用户黑名单", "拒绝名单内的人；名单为空时不限制。", "不放行的人"],
    white: ["用户白名单", "只放行名单内的人和审批员；名单为空时全部拒绝。", "放行的人"],
    placeholder: "输入账号后按回车，可一次粘贴多个",
  },
  block_groups: {
    black: ["群黑名单", "不进名单内的群；名单为空时不限制。", "不进的群"],
    white: ["群白名单", "只进名单内的群，审批员邀请的除外；名单为空时全部拒绝。已经在的群不会退出。", "可以进的群"],
    placeholder: "输入群号后按回车，可一次粘贴多个",
  },
  use_users: {
    black: ["用户黑名单", "名单内的人在群里和私聊都不能用；他们在群里的发言仍会检查违禁词。", "不能用的人"],
    white: ["用户白名单", "只有名单内的人能私聊使用，名单为空时所有人都不能；群里的人不受影响，由群名单决定。", "能私聊使用的人"],
    placeholder: "输入账号后按回车，可一次粘贴多个",
  },
  use_groups: {
    black: ["群黑名单", "名单内的群不能用；名单为空时不限制。", "不能用的群"],
    white: ["群白名单", "只有名单内的群能用；名单为空时所有群都不能用。", "能用的群"],
    placeholder: "输入群号后按回车，可一次粘贴多个",
  },
};

const BILLING_HINTS = {
  免费: "不收费，也不限制使用",
  按用量: "按「价格管理」里每个模型的价格乘以倍率，从余额里扣；有效期内不扣",
  按天: "有效期内不限用量；到期后有人使用时，从余额扣除一天的费用",
};

const clone = (value) => structuredClone(value);
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

const imageCache = new Map();

export class Editor {
  /**
   * @param root 挂载点
   * @param api  后端调用 (path, body) => Promise
   * @param meta bootstrap 返回的字段说明
   * @param onsaved 保存成功后的回调，用来刷新列表
   * @param kind 设置的种类：group 群、chat 私聊、account 机器人账号、bot 单个机器人、stats 数据统计
   */
  constructor(root, { api, upload, meta, onsaved, kind }) {
    this.root = root;
    this.api = api;
    this.uploadFile = upload;
    this.meta = meta;
    this.onsaved = onsaved;
    this.kind = kind;
    this.tabs = KINDS[kind].tabs;
    this.tab = this.tabs[0].key;
    this.clear();
  }

  clear() {
    this.detail = null;
    this.platform = null;
    this.drafts = {};
    this.root.replaceChildren();
  }

  get isGroup() {
    return Boolean(this.detail?.group_id);
  }

  /** 正在编辑某一个群或私聊，而不是平台默认。 */
  get isSingle() {
    return Boolean(this.detail?.group_id || this.detail?.chat_id);
  }

  show(platform, detail) {
    this.platform = platform;
    this.detail = detail;
    this.caps = new Set(detail.caps);
    this.drafts = {};
    // 申请的备注和理由：处理一条后会重画，别的行里写到一半的内容要留着
    this.remarks = new Map();
    for (const name of Object.keys(detail.sections)) this.resetDraft(name);
    const extra = { group: ["blacklist", "curfew", "wallet"], chat: ["wallet"], account: Object.keys(BLOCKED), bot: ["bot", "requests"], stats: ["speech", "reports"] }[this.kind];
    for (const name of extra) this.resetDraft(name);
    this.render();
  }

  // ---------- 草稿 ----------

  base(name) {
    if (name === "blacklist") return { own: true, config: this.detail.blacklist.map((x) => x.id) };
    if (BLOCKED[name]) return { own: true, config: this.lists(this.detail.blocked[BLOCKED[name]]) };
    if (PLAIN.includes(name)) return { own: true, config: null };
    if (name === "bot") {
      const { name: nickname, signature, status } = this.detail.bot;
      return { own: true, config: { name: nickname, signature, status, avatar: "" } };
    }
    if (name === "curfew") {
      const curfew = this.detail.curfew;
      return { own: true, config: { enable: Boolean(curfew), start: curfew?.start ?? "23:00", end: curfew?.end ?? "06:00" } };
    }
    const section = this.detail.sections[name];
    // 平台默认没有「跟随」的概念，始终可以直接编辑
    return { own: this.isSingle ? section.own : true, config: section.config };
  }

  lists({ white, black_list, white_list }) {
    return { white, black_list: black_list.map((x) => x.id), white_list: white_list.map((x) => x.id) };
  }

  resetDraft(name) {
    this.drafts[name] = clone(this.base(name));
  }

  dirty(name) {
    const base = this.base(name);
    const draft = this.drafts[name];
    if (draft.own !== base.own) return true;
    return draft.own && !same(draft.config, base.config);
  }

  get changed() {
    return this.detail ? Object.keys(this.drafts).filter((name) => this.dirty(name)) : [];
  }

  /** 有未保存的修改时先询问，返回是否可以离开。 */
  async canLeave() {
    if (!this.changed.length) return true;
    const names = this.changed.map((name) => CARD_INFO[name][0]).join("、");
    return confirm("放弃未保存的修改？", `「${names}」还没有保存，离开后会丢失。`, "放弃修改", true);
  }

  // ---------- 渲染 ----------

  supported(name) {
    if (name === "curfew" && !this.isGroup) return false;
    if (name === "wallet" && !this.isSingle) return false;
    if (["speech", "reports"].includes(name) && !this.isGroup) return false;
    // 一项管理功能都没有的平台，没有指令可以设权限
    if (name === "perms" && !this.caps.size) return false;
    return !NEEDS[name].length || NEEDS[name].some((cap) => this.caps.has(cap));
  }

  render() {
    const usable = this.tabs.map((tab) => ({ ...tab, cards: tab.cards.filter((c) => this.supported(c)) })).filter((t) => t.cards.length);
    if (!usable.length) {
      this.root.replaceChildren(empty(KINDS[this.kind].none, h("p", { class: "muted" }, "各平台支持的功能见左侧「平台能力」")));
      return;
    }
    const current = usable.find((t) => t.key === this.tab) ?? usable[0];
    this.tab = current.key;
    this.tabButtons = {};
    const bar = h(
      "div",
      { class: "tabs", role: "tablist" },
      usable.map((tab) => {
        const btn = h(
          "button",
          {
            type: "button",
            role: "tab",
            "aria-selected": String(tab === current),
            class: tab === current ? "active" : "",
            onclick: () => {
              this.tab = tab.key;
              this.render();
            },
          },
          tab.label,
          tab.key === "requests" && this.detail.requests.length ? h("span", { class: "count" }, this.detail.requests.length) : null,
          h("i", { class: "dot", title: "有未保存的修改" }),
        );
        this.tabButtons[tab.key] = { btn, cards: tab.cards };
        return btn;
      }),
    );
    // 没连着的账号不是平台不支持，不用列
    const missing = this.detail.online === false ? [] : this.tabs.flatMap((t) => t.cards).filter((c) => !this.supported(c) && NEEDS[c].length && (c !== "curfew" || this.isGroup));
    this.root.replaceChildren(
      bar,
      h(
        "div",
        { class: "cards" },
        current.cards.map((name) => this.card(name)),
      ),
      missing.length
        ? h("p", { class: "muted footnote" }, `当前平台没有提供接口，不可用：${missing.map((c) => CARD_INFO[c][0]).join("、")}`)
        : "",
    );
    bar.querySelector(".active")?.scrollIntoView({ block: "nearest", inline: "nearest" });
    this.syncDots();
  }

  syncDots() {
    for (const { btn, cards } of Object.values(this.tabButtons ?? {})) {
      btn.classList.toggle("dirty", cards.some((name) => this.drafts[name] && this.dirty(name)));
    }
  }

  card(name) {
    const el = h("section", { class: "card", "data-section": name });
    const draw = () => {
      const draft = this.drafts[name];
      const [title, desc] = CARD_INFO[name];
      const inherits = this.isSingle && name in this.detail.sections;
      const following = inherits && !draft.own;
      const footer = h("div", { class: "card-foot" });
      const update = () => {
        const dirty = this.dirty(name);
        footer.classList.toggle("dirty", dirty);
        for (const btn of footer.querySelectorAll("[data-dirty]")) btn.disabled = !dirty;
        this.syncDots();
      };
      const shown = following ? this.detail.sections[name].default : draft.config;
      const body = h("div", { class: "card-body" }, this.body(name, shown, update, draw));
      if (following) body.inert = true;
      el.classList.toggle("following", following);
      el.replaceChildren(
        h(
          "header",
          { class: "card-head" },
          h("div", {}, h("h3", {}, title), h("p", {}, desc)),
          inherits &&
            h(
              "div",
              { class: "segmented", role: "group", "aria-label": `${title}的配置来源` },
              [
                [false, "跟随默认"],
                [true, "单独设置"],
              ].map(([own, label]) =>
                h(
                  "button",
                  {
                    type: "button",
                    class: draft.own === own ? "active" : "",
                    "aria-pressed": String(draft.own === own),
                    onclick: () => {
                      if (draft.own === own) return;
                      draft.own = own;
                      // 改成单独设置时，以当前生效的默认值为起点
                      if (own && !this.base(name).own) draft.config = clone(this.detail.sections[name].default);
                      draw();
                    },
                  },
                  label,
                ),
              ),
            ),
        ),
        body,
        PLAIN.includes(name) ? "" : footer,
      );
      footer.append(...this.footer(name, draft, draw).filter(Boolean));
      update();
    };
    draw();
    return el;
  }

  footer(name, draft, draw) {
    const testable = ["welcome", "leave", "kick"].includes(name) && this.isGroup && this.platform.online;
    const left = [];
    if (testable) {
      const btn = button("发送测试", {
        iconName: "send",
        small: true,
        title: "把当前填写的内容发到这个群，不需要先保存",
        onclick: () => this.test(btn, name, draft),
      });
      left.push(btn);
    }
    if (!this.isSingle && this.detail.sections[name]?.own) {
      const btn = button("恢复内置默认", {
        iconName: "undo",
        small: true,
        onclick: async () => {
          if (!(await confirm("恢复内置默认？", `「${CARD_INFO[name][0]}」会变回插件自带的设置${KINDS[this.kind].follow}。`, "恢复"))) return;
          await busy(btn, () => this.saveSection(name, null, draw));
        },
      });
      left.push(btn);
    }
    const save = button("保存", { kind: "primary", onclick: () => busy(save, () => this.save(name, draft, draw)).then(() => this.syncFoot(save)) });
    const cancel = button("撤销", {
      onclick: () => {
        this.resetDraft(name);
        draw();
      },
    });
    save.dataset.dirty = cancel.dataset.dirty = "1";
    return [...left, h("span", { class: "spacer" }), cancel, save];
  }

  syncFoot(btn) {
    const name = btn.closest("[data-section]")?.dataset.section;
    if (name) btn.disabled = !this.dirty(name);
  }

  // ---------- 保存 ----------

  scope() {
    return { platform_id: this.detail.platform_id, group_id: this.detail.group_id, chat_id: this.detail.chat_id };
  }

  async save(name, draft, draw) {
    try {
      if (draft.own) this.validate(name, draft.config);
    } catch (error) {
      toast(error.message, "error");
      return;
    }
    if (name === "blacklist") {
      await this.run(async () => {
        const { blacklist } = await this.api("blacklist", { ...this.scope(), users: draft.config, before: this.base(name).config });
        this.detail.blacklist = blacklist;
      }, name, draw);
    } else if (BLOCKED[name]) {
      await this.run(async () => {
        const { blocked } = await this.api("account/blacklist", { platform_id: this.detail.platform_id, kind: BLOCKED[name], ...draft.config, before: this.base(name).config });
        this.detail.blocked[BLOCKED[name]] = blocked[BLOCKED[name]];
      }, name, draw);
    } else if (name === "curfew") {
      await this.run(async () => {
        const { curfew } = await this.api("curfew", { ...this.scope(), ...draft.config });
        this.detail.curfew = curfew;
      }, name, draw);
    } else if (name === "bot") {
      await this.saveBot(draft, draw);
    } else {
      await this.saveSection(name, draft.own ? draft.config : null, draw);
    }
  }

  async saveSection(name, config, draw) {
    await this.run(async () => {
      const result = await this.api("group/section", { ...this.scope(), section: name, config });
      this.detail.sections[name] = { ...this.detail.sections[name], own: result.own, config: result.config };
    }, name, draw);
  }

  /** 几项分别提交，部分失败时只留下没改成的。 */
  async saveBot(draft, draw) {
    const { detail } = this;
    const base = this.base("bot").config;
    const changes = Object.fromEntries(Object.entries(draft.config).filter(([key, value]) => value !== base[key]));
    try {
      const result = await this.api("bot/profile", { platform_id: detail.platform_id, bot_id: detail.bot_id, changes });
      detail.bot = result.bot;
      if (result.errors.length) toast(result.errors.join("；"), "error");
      else toast("已修改");
      this.onsaved?.(detail);
      if (this.detail !== detail) return;
      const failed = Object.keys(changes).filter((key) => !result.done.includes(key));
      this.resetDraft("bot");
      for (const key of failed) this.drafts.bot.config[key] = changes[key];
      draw();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  async run(task, name, draw) {
    const { detail } = this;
    try {
      await task();
    } catch (error) {
      toast(error.message, "error");
      return;
    }
    toast("已保存");
    this.onsaved?.(detail);
    // 保存期间用户可能已经切到别的群
    if (this.detail !== detail) return;
    this.resetDraft(name);
    draw();
  }

  validate(name, config) {
    if (name === "curfew") {
      if (config.enable && (!config.start || !config.end)) throw new Error("宵禁时间应为 24 小时制，如 23:00");
      return;
    }
    if (name === "chat" && (!config.start || !config.end)) throw new Error("勿扰时段应为 24 小时制，如 23:00");
    if (name === "bot" && this.caps.has("bot_name") && !config.name.trim()) throw new Error("昵称不能为空");
    checkStats(name, config);
    const holes = (value) => value === null || (typeof value === "object" && Object.values(value).some(holes));
    if (holes(config)) throw new Error("有数值没有填写或超出范围，请检查标红的输入框");
    if (name === "vote") {
      const [low, high] = config.random_ban_time.split("~").map(Number);
      if (!low || !high) throw new Error("随机禁言范围应在 1 秒到 30 天之间");
    }
  }

  async test(btn, name, draft) {
    const config = draft.own ? draft.config : this.detail.sections[name].default;
    await busy(btn, async () => {
      try {
        this.validate(name, config);
        await this.api("test", { ...this.scope(), section: name, config });
        toast("测试消息已发送");
      } catch (error) {
        toast(error.message, "error");
      }
    });
  }

  // ---------- 各分区内容 ----------

  body(name, data, update, redraw) {
    const set = (key) => (value) => {
      data[key] = value;
      update();
    };
    return this[`body_${name}`](data, set, update, redraw);
  }

  message(data, set, { title, hint, kick }) {
    const names = this.meta.placeholders.filter((p) => kick || !p.startsWith("operator"));
    const area = h("textarea", {
      class: "input",
      rows: 3,
      maxlength: 2000,
      "aria-label": `${title}文案`,
      placeholder: "留空则只发图片",
      oninput: () => set("text")(area.value),
    });
    area.value = data.text;
    const insert = (name) => {
      area.setRangeText(`{${name}}`, area.selectionStart, area.selectionEnd, "end");
      area.focus();
      set("text")(area.value);
    };
    return [
      row(title, hint, toggle(data.enabled, set("enabled"), title)),
      row(
        "文案",
        null,
        [
          area,
          h(
            "div",
            { class: "chips" },
            h("span", { class: "muted" }, "点击插入："),
            names.map((n) => h("button", { type: "button", class: "chip", title: `{${n}}`, onclick: () => insert(n) }, PLACEHOLDER_LABELS[n] ?? n)),
          ),
        ],
        { stack: true },
      ),
      row("图片", "PNG、JPG、GIF、WebP，单张不超过 20 MB；放多张时每次随机发一张", this.images(data, set("images")), { stack: true }),
      this.channel(data, set),
    ];
  }

  channel(data, set) {
    // 频道按群（服务器）区分，平台默认里没法选
    if (!this.platform.has_channels || !this.isGroup) return null;
    const options = [{ value: "", label: "自动选择" }, ...this.detail.channels.map((c) => ({ value: c.id, label: `# ${c.name}` }))];
    if (data.channel && options.every((o) => o.value !== data.channel)) options.push({ value: data.channel, label: data.channel });
    return row("发送到哪个频道", "自动选择时优先用平台的系统频道", select(options, data.channel, set("channel"), { label: "发送频道", width: 200 }));
  }

  body_welcome(data, set) {
    return [
      this.message(data, set, { title: "发送欢迎消息", hint: "关闭后不发欢迎，下面的进群禁言仍然有效" }),
      row("@ 新成员", "在欢迎消息开头 @ 新成员", toggle(data.at, set("at"), "@ 新成员")),
      row("延迟发送", "等新成员加载完聊天界面再发，避免看不到", number(data.delay, set("delay"), { max: 60, step: 0.5, label: "延迟发送", suffix: "秒" })),
      this.caps.has("mute") && row("进群禁言", "新成员进群后先禁言一段时间，0 为关闭", duration(data.mute_time, set("mute_time"), { label: "进群禁言时长" })),
    ];
  }

  body_leave(data, set) {
    const block = ["kick", "join_request"].some((c) => this.caps.has(c));
    return [
      this.message(data, set, { title: "发送通知", hint: this.caps.has("kick_event") ? null : "这个平台无法区分主动退群和被踢，两种情况都用这里的内容" }),
      block && row("退群后拉黑", "主动退群的人加入进群黑名单", toggle(data.block, set("block"), "退群后拉黑")),
    ];
  }

  body_kick(data, set) {
    if (!this.caps.has("kick_event")) {
      return h("p", { class: "notice" }, "这个平台不提供成员是否被踢的信息，被踢时会按「主动退群」发送。");
    }
    return this.message(data, set, { title: "发送通知", kick: true });
  }

  body_join(data, set) {
    return [
      row("通知发给机器人管理员", "开启后审核通知私聊发给管理员，不在群里发", toggle(data.admin_audit, set("admin_audit"), "通知发给机器人管理员")),
      this.platform.name === "aiocqhttp" &&
        row("QQ 等级门槛", "低于这个等级自动拒绝，0 为不限制", number(data.min_level, set("min_level"), { max: 1000, label: "QQ 等级门槛", suffix: "级" })),
      row("最大尝试次数", "同一个人未命中白词的申请达到次数后拉黑，0 为不限制", number(data.max_time, set("max_time"), { max: 100, label: "最大尝试次数", suffix: "次" })),
      row("白词", "申请里包含任意一个就自动通过", tags(data.accept_words, set("accept_words"), { label: "白词", placeholder: "输入后按回车，可一次粘贴多个" }), { stack: true }),
      row("未命中白词自动拒绝", "关闭时，未命中的申请由人工处理", toggle(data.no_match_reject, set("no_match_reject"), "未命中白词自动拒绝")),
      row("黑词", "申请里包含任意一个就自动拒绝", tags(data.reject_words, set("reject_words"), { label: "黑词", placeholder: "输入后按回车，可一次粘贴多个" }), { stack: true }),
      row("命中黑词自动拉黑", null, toggle(data.reject_word_block, set("reject_word_block"), "命中黑词自动拉黑")),
    ];
  }

  body_blacklist(data, set, update) {
    const info = new Map(this.detail.blacklist.map((x) => [x.id, x.reason]));
    return row(
      this.isGroup ? "本群黑名单" : "所有群共用的黑名单",
      this.isGroup ? "只对这个群生效；所有群共用的名单在「默认配置」里" : "对这个平台的所有群生效",
      tags(
        data,
        (value) => {
          this.drafts.blacklist.config = value;
          update();
        },
        { label: "黑名单", placeholder: "输入账号后按回车，可一次粘贴多个", describe: (id) => (info.get(id) ? `${id}：${info.get(id)}` : id) },
      ),
      { stack: true },
    );
  }

  blocked(name, data, update, redraw) {
    const mode = data.white ? "white" : "black";
    const key = `${mode}_list`;
    const [title, hint, label] = LIST_MODES[name][mode];
    const info = new Map(this.detail.blocked[BLOCKED[name]][key].map((x) => [x.id, x.reason]));
    return [
      row(
        title,
        hint,
        h(
          "div",
          { class: "segmented", role: "group", "aria-label": `${CARD_INFO[name][0]}的类型` },
          [
            [false, "黑名单"],
            [true, "白名单"],
          ].map(([white, text]) =>
            h(
              "button",
              {
                type: "button",
                class: data.white === white ? "active" : "",
                "aria-pressed": String(data.white === white),
                onclick: () => {
                  if (data.white === white) return;
                  data.white = white;
                  redraw();
                },
              },
              text,
            ),
          ),
        ),
      ),
      row(
        label,
        null,
        tags(
          data[key],
          (value) => {
            data[key] = value;
            update();
          },
          { label: title, placeholder: LIST_MODES[name].placeholder, describe: (id) => (info.get(id) ? `${id}：${info.get(id)}` : id) },
        ),
        { stack: true },
      ),
    ];
  }

  body_block_users(data, set, update, redraw) {
    return this.blocked("block_users", data, update, redraw);
  }

  body_block_groups(data, set, update, redraw) {
    return this.blocked("block_groups", data, update, redraw);
  }

  body_use_users(data, set, update, redraw) {
    return this.blocked("use_users", data, update, redraw);
  }

  body_use_groups(data, set, update, redraw) {
    return this.blocked("use_groups", data, update, redraw);
  }

  body_refuse(data, set) {
    return [
      row("回复提示", "关闭时不回复", toggle(data.notice, set("notice"), "回复提示")),
      row("提示内容", null, this.textarea("提示内容", data.text, set("text")), { stack: true }),
    ];
  }

  textarea(label, value, onchange) {
    const area = h("textarea", { class: "input", rows: 2, maxlength: 500, "aria-label": label, oninput: () => onchange(area.value) });
    area.value = value;
    return area;
  }

  body_wallet() {
    const { detail } = this;
    const { balance, expires_at: expires } = detail.wallet;
    const edit = button("修改", {
      kind: "tonal",
      onclick: async () => {
        const id = detail.group_id || detail.chat_id;
        const wallet = await editWallet(this.api, { platform_id: detail.platform_id, id, chat: !detail.group_id }, detail.wallet);
        if (!wallet) return;
        detail.wallet = wallet;
        if (this.detail === detail) this.render();
      },
    });
    return row(`余额 ${balance}`, expiryText(expires), edit);
  }

  charging(data, set, redraw) {
    const modes = this.meta.billing_modes.map((mode) =>
      h(
        "button",
        {
          type: "button",
          class: data.mode === mode ? "active" : "",
          "aria-pressed": String(data.mode === mode),
          onclick: () => {
            if (data.mode === mode) return;
            data.mode = mode;
            redraw();
          },
        },
        mode,
      ),
    );
    const paid = data.mode !== "免费";
    return [
      row("收费方式", BILLING_HINTS[data.mode], h("div", { class: "segmented", role: "group", "aria-label": "收费方式" }, modes)),
      data.mode === "按用量" && row("倍率", "模型价格乘以倍率就是实际收费；1 为原价，0.5 为半价，0 为免费", number(data.rate, set("rate"), { max: 1000, step: 0.1, label: "倍率", suffix: "倍" })),
      data.mode === "按天" && row("每天的价格", "到期后从余额扣除的金额，每次延长 24 小时；填 0 则不能用余额续期，只能充值天数卡", number(data.day_price, set("day_price"), { max: 1000000, step: 0.01, label: "每天的价格", suffix: "/天" })),
      paid && row("停用机器人的全部功能", "没余额或到期后，指令、欢迎、进群审核和其他插件也停用；关闭时只停大模型，充值和查余额始终能用", toggle(data.stop_all, set("stop_all"), "停用机器人的全部功能")),
      paid && row("没余额或到期时提示", "有人私聊、@ 机器人或发指令时，每次都提示；关闭时不回复", toggle(data.notice, set("notice"), "没余额或到期时提示")),
      paid && row("余额不足的提示", "{command} 会换成充值指令", this.textarea("余额不足的提示", data.empty_text, set("empty_text")), { stack: true }),
      data.mode === "按天" && row("到期的提示", "{command} 会换成充值指令", this.textarea("到期的提示", data.expired_text, set("expired_text")), { stack: true }),
    ];
  }

  body_billing(data, set, update, redraw) {
    return this.charging(data, set, redraw);
  }

  body_chat_billing(data, set, update, redraw) {
    return this.charging(data, set, redraw);
  }

  body_audit(data, set) {
    const modes = this.meta.contact_modes.map((x) => ({ value: x, label: x }));
    const group = h("input", { class: "input", type: "text", maxlength: 64, placeholder: "留空则私聊审批员", "aria-label": "审批群", oninput: () => set("group")(group.value.trim()) });
    group.value = data.group;
    const greet = h("textarea", { class: "input", rows: 2, maxlength: 2000, placeholder: "留空则不发送", "aria-label": "加好友后发送的消息", oninput: () => set("greet")(greet.value) });
    greet.value = data.greet;
    return [
      row("好友申请", "人工审核会发通知给审批员，引用通知发「同意」「拒绝」或「拉黑」", select(modes, data.friend, set("friend"), { label: "好友申请", width: 140 })),
      row("群邀请", "有人邀请机器人进群时", select(modes, data.invite, set("invite"), { label: "群邀请", width: 140 })),
      row("审批群", "填群号后通知都发到这个群，机器人要在群里", h("span", { class: "with-suffix", style: "--w:200px" }, group)),
      row("审批员", "能处理好友申请和群邀请；机器人管理员始终是审批员，不用填", tags(data.users, set("users"), { label: "审批员", placeholder: "输入账号后按回车，可一次粘贴多个" }), { stack: true }),
      row("加好友后发送的消息", "同意好友申请后私聊发给对方", greet, { stack: true }),
    ];
  }

  body_alert(data, set) {
    const leave = this.caps.has("leave");
    const qq = this.platform.name === "aiocqhttp";
    return [
      row("通知审批员", "发到审批群，没有填审批群就私聊审批员", toggle(data.enabled, set("enabled"), "通知审批员")),
      row("在群里回应", "成为管理员或按规则退群时，在群里发送说明", toggle(data.reply, set("reply"), "在群里回应")),
      row("被踢后拉黑群", "以后邀请机器人进这个群会被拒绝", toggle(data.block_group, set("block_group"), "被踢后拉黑群")),
      row("被踢后拉黑操作者", "审批员不会被拉黑", toggle(data.block_user, set("block_user"), "被踢后拉黑操作者")),
      leave &&
        h(
          "div",
          { class: "perm-group" },
          h("h4", {}, "自动退群"),
          h("p", { class: "config-hint" }, "数值填 0 表示不限制。审批员拉进去的、人工同意过的群不受进群规则影响。"),
        ),
      leave && row("最少群人数", "进群时人数少于这个值就退出", number(data.min_size, set("min_size"), { max: 100000, label: "最少群人数", suffix: "人" })),
      leave && row("最多群人数", "进群时人数超过这个值就退出", number(data.max_size, set("max_size"), { max: 100000, label: "最多群人数", suffix: "人" })),
      leave && row("最多加入的群数", "已经加满时，新进的群会退出", number(data.max_groups, set("max_groups"), { max: 100000, label: "最多加入的群数", suffix: "个" })),
      leave && qq && row("禁言退群时长", "禁言时长超过这个值就退出", duration(data.ban_time, set("ban_time"), { label: "禁言退群时长" })),
      leave && this.caps.has("members") && row("互斥成员", "新进的群里有这些账号就退出，可以填你的其他机器人", tags(data.mutual, set("mutual"), { label: "互斥成员", placeholder: "输入账号后按回车，可一次粘贴多个" }), { stack: true }),
    ];
  }

  body_inspect(data, set) {
    return [
      row("抽查条数", "指令没写数量时取最近多少条", number(data.count, set("count"), { min: 1, max: 200, label: "抽查条数", suffix: "条" })),
      row("每批转发条数", "超过时分成多个合并转发", number(data.batch, set("batch"), { min: 1, max: 100, label: "每批转发条数", suffix: "条" })),
      row("自动抽查新群", "机器人进新群后，把聊天记录转发给审批员", toggle(data.new_group, set("new_group"), "自动抽查新群")),
      row("进群后等待", "等群里有新消息再抽查", number(data.delay, set("delay"), { max: 3600, label: "进群后等待", suffix: "秒" })),
    ];
  }

  body_guard(data, set) {
    const mute = this.caps.has("mute");
    return [
      row("内置词库", "使用插件自带的敏感词库", toggle(data.builtin_ban, set("builtin_ban"), "内置词库")),
      row("自定义违禁词", "不区分大小写，命中的消息会被撤回", tags(data.custom_ban_words, set("custom_ban_words"), { label: "自定义违禁词", placeholder: "输入后按回车，可一次粘贴多个" }), {
        stack: true,
      }),
      mute && row("命中后禁言", "0 为只撤回、不禁言", duration(data.word_ban_time, set("word_ban_time"), { label: "命中后禁言时长" })),
      mute &&
        row(
          "刷屏禁言",
          `连续 ${this.meta.settings.spam_count} 条消息间隔都小于 ${this.meta.settings.spam_interval} 秒视为刷屏，0 为关闭检测；判定标准在「全局设置」里改`,
          duration(data.spamming_ban_time, set("spamming_ban_time"), { label: "刷屏禁言时长" }),
        ),
    ];
  }

  /** 开始和结束两个时刻。 */
  period(data, set) {
    const time = (key, label) => {
      // 系统的时间控件在部分语言下是 12 小时制，这里统一用 24 小时
      const input = h("input", { type: "text", class: "input time", inputmode: "numeric", maxlength: 5, placeholder: "23:00", "aria-label": label });
      const parse = () => {
        const match = input.value.trim().match(/^(\d{1,2})[:：]?(\d{2})$/);
        return match && match[1] < 24 && match[2] < 60 ? `${match[1].padStart(2, "0")}:${match[2]}` : null;
      };
      input.value = data[key] ?? "";
      input.addEventListener("input", () => {
        input.classList.toggle("invalid", !parse());
        set(key)(parse());
      });
      input.addEventListener("blur", () => {
        input.value = parse() ?? input.value;
      });
      return input;
    };
    return row("时段", "结束时间早于开始时间表示到第二天", h("span", { class: "inline" }, time("start", "开始时间"), "至", time("end", "结束时间")));
  }

  body_curfew(data, set, update, redraw) {
    return [
      row(
        "每日宵禁",
        this.detail.curfew?.active ? "正在宵禁，关闭会立即解除全体禁言" : null,
        toggle(
          data.enable,
          (value) => {
            data.enable = value;
            redraw();
          },
          "每日宵禁",
        ),
      ),
      data.enable && this.period(data, set),
    ];
  }

  body_chat(data, set, update, redraw) {
    const flip = (key) => (value) => {
      data[key] = value;
      redraw();
    };
    const text = h("textarea", { class: "input", rows: 2, maxlength: 500, placeholder: "留空则直接忽略", "aria-label": "不回应时的提示", oninput: () => set("text")(text.value) });
    text.value = data.text;
    return [
      row("回应私聊", "关闭后不回应私聊；机器人管理员和审批员不受限制", toggle(data.enabled, flip("enabled"), "回应私聊")),
      data.enabled &&
        !this.isSingle &&
        this.caps.has("friends") &&
        row("只回应好友", "不回应临时会话等陌生人的私聊；「私聊回应」单独设置过的人不受这一项影响", toggle(data.friend_only, set("friend_only"), "只回应好友")),
      data.enabled && row("勿扰时段", "每天在这段时间不回应", toggle(data.quiet, flip("quiet"), "勿扰时段")),
      data.enabled && data.quiet && this.period(data, set),
      row("不回应时的提示", "对同一个人十分钟内只提示一次", text, { stack: true }),
    ];
  }

  body_chat_guard(data, set) {
    const { spam_count: count, spam_interval: interval } = this.meta.settings;
    return [
      row("内置词库", "使用插件自带的敏感词库", toggle(data.builtin_ban, set("builtin_ban"), "内置词库")),
      row("自定义违禁词", "不区分大小写，命中的消息不会回应", tags(data.custom_ban_words, set("custom_ban_words"), { label: "自定义违禁词", placeholder: "输入后按回车，可一次粘贴多个" }), { stack: true }),
      row("命中后暂停回应", "0 为只忽略这一条", duration(data.word_ban_time, set("word_ban_time"), { label: "命中后暂停回应时长" })),
      row(
        "刷屏后暂停回应",
        `连续 ${count} 条消息间隔都小于 ${interval} 秒视为刷屏，0 为关闭检测；判定标准在「全局设置」里改`,
        duration(data.spamming_ban_time, set("spamming_ban_time"), { label: "刷屏后暂停回应时长" }),
      ),
      row("告诉对方原因", "命中违禁词或刷屏时回复一句说明", toggle(data.notice, set("notice"), "告诉对方原因")),
    ];
  }

  body_chat_perms(data, set) {
    const all = this.meta.chat_commands;
    const usable = all.filter((c) => !c.caps.length || c.caps.some((cap) => this.caps.has(cap)));
    const flip = (key) => (on) => {
      const allow = all.map((c) => c.key).filter((x) => (x === key ? on : data.allow.includes(x)));
      set("allow")(allow);
    };
    return [
      h("p", { class: "notice" }, "除了「盒」，这些指令操作的是机器人账号，能看到或改动所有群和好友，请只为可信任的人开启。"),
      usable.map((c) => row(c.label, c.desc, toggle(data.allow.includes(c.key), flip(c.key), c.label))),
      h("p", { class: "config-hint perm-note" }, "机器人管理员始终能用全部指令；「同意」「拒绝」「忽略」「拉黑」由审批员使用，在「默认配置 → 机器人账号」里设置。"),
    ];
  }

  body_vote(data, set) {
    const range = data.random_ban_time.split("~").map((x) => Number(x) || null);
    const save = (index) => (value) => {
      range[index] = value;
      set("random_ban_time")(range.map((x) => x ?? "").join("~"));
    };
    return [
      row(
        "随机禁言范围",
        "指令没写时长时使用",
        h("span", { class: "inline" }, duration(range[0], save(0), { label: "最短", min: 1 }), "至", duration(range[1], save(1), { label: "最长", min: 1 })),
      ),
    ];
  }

  body_perms(data, set, update) {
    const levels = this.meta.levels.map((x) => ({ value: x, label: x }));
    const groups = new Map();
    for (const perm of this.meta.perms) {
      if (perm.caps.length && !perm.caps.some((c) => this.caps.has(c))) continue;
      if (!groups.has(perm.category)) groups.set(perm.category, []);
      groups.get(perm.category).push(perm);
    }
    return [
      this.platform.name === "aiocqhttp" &&
        row("高等级成员", "群等级达到这个值即为「高等级成员」", number(data.level_threshold, set("level_threshold"), { max: 1000, label: "高等级成员的群等级", suffix: "级" })),
      [...groups].map(([category, perms]) =>
        h(
          "div",
          { class: "perm-group" },
          h("h4", {}, category),
          h(
            "div",
            { class: "perm-grid" },
            perms.map((perm) =>
              h(
                "div",
                { class: "perm" },
                h("span", {}, perm.label),
                select(
                  levels,
                  data.items[perm.key],
                  (value) => {
                    data.items[perm.key] = value;
                    update();
                  },
                  { label: `${perm.label}的权限`, small: true, width: 124 },
                ),
              ),
            ),
          ),
        ),
      ),
    ];
  }

  body_profile(data, set, update) {
    const flip = (label) => (event) => {
      const on = !data.items.includes(label);
      event.currentTarget.classList.toggle("active", on);
      event.currentTarget.setAttribute("aria-pressed", String(on));
      set("items")(this.meta.profile_fields.filter((x) => (x === label ? on : data.items.includes(x))));
    };
    return [
      row("展示新成员", "有人进群时自动发送新成员的资料卡片", toggle(data.enter, set("enter"), "展示新成员")),
      row("展示主动退群的成员", "被踢的不展示", toggle(data.leave, set("leave"), "展示主动退群的成员")),
      row("自动撤回", "卡片发出多久后撤回，0 为不撤回", number(data.recall_time, set("recall_time"), { max: 110, label: "自动撤回", suffix: "秒" })),
      row("手机号打码", "对方公开的完整手机号只显示前三位和后四位", toggle(data.desensitize, set("desensitize"), "手机号打码")),
      row("保护名单", this.isGroup ? "别人查不到这些人的资料；默认配置里的名单在这里也有效" : "别人查不到这些人的资料；机器人管理员始终受保护，不用填", tags(data.protect, set("protect"), { label: "保护名单", placeholder: "输入账号后按回车，可一次粘贴多个" }), { stack: true }),
      row(
        "显示内容",
        "点击切换；对方没有公开的不会显示",
        h(
          "div",
          { class: "chips picks" },
          this.meta.profile_fields.map((label) => {
            const on = data.items.includes(label);
            return h("button", { type: "button", class: `chip${on ? " active" : ""}`, "aria-pressed": String(on), onclick: flip(label) }, label);
          }),
        ),
        { stack: true },
      ),
    ];
  }

  body_speech() {
    return speechCard(this);
  }

  body_reports() {
    return reportsCard(this);
  }

  body_stats(...args) {
    return statsBody(this, ...args);
  }

  body_report(...args) {
    return reportBody(this, ...args);
  }

  body_comic(...args) {
    return comicBody(this, ...args);
  }

  body_album(data, set) {
    const name = h("input", { class: "input", type: "text", maxlength: 60, placeholder: "留空则用第一个相册", "aria-label": "默认相册", oninput: () => set("name")(name.value.trim()) });
    name.value = data.name;
    return [
      row("默认相册", "指令没写相册名时传到哪里", h("span", { class: "with-suffix", style: "--w:200px" }, name)),
      row("显示等级和头衔", "把文字画成聊天截图时，昵称前带上群等级和头衔", toggle(data.show_title, set("show_title"), "显示等级和头衔")),
    ];
  }

  body_bot(data, set) {
    const { bot, statuses } = this.detail;
    const name = h("input", { class: "input", type: "text", maxlength: 60, "aria-label": "昵称", oninput: () => set("name")(name.value) });
    name.value = data.name;
    const signature = h("textarea", { class: "input", rows: 2, maxlength: 200, placeholder: "留空则没有签名", "aria-label": "签名", oninput: () => set("signature")(signature.value) });
    signature.value = data.signature;
    const options = statuses.map((x) => ({ value: x, label: x }));
    // 在别处设置的状态不在列表里，原样显示，不改就不会动它
    if (!statuses.includes(bot.status)) options.unshift({ value: bot.status, label: bot.status || "未知" });
    return [
      this.caps.has("bot_name") && row("昵称", null, h("span", { class: "with-suffix", style: "--w:260px" }, name)),
      this.caps.has("bot_status") && row("在线状态", null, select(options, data.status, set("status"), { label: "在线状态", width: 200 })),
      this.caps.has("bot_signature") && row(this.platform.name === "telegram" ? "简介" : "签名", null, signature, { stack: true }),
      this.caps.has("bot_avatar") && row("换头像", "PNG、JPG、GIF、WebP，不超过 20 MB；保存后生效", this.picture(data.avatar, set("avatar")), { stack: true }),
    ];
  }

  body_persona(data, set, update) {
    const { personas } = this.detail;
    const change = (id, key, value) => {
      const look = { name: "", avatar: "", ...data.looks[id], [key]: value };
      // 全空的不留记录，改回原样后就不算有修改
      if (look.name || look.avatar) data.looks[id] = look;
      else delete data.looks[id];
      update();
    };
    return [
      row("切换人格时同步", "在 AstrBot 里给某个群或私聊换了人格后，机器人的昵称和头像随之更换；昵称和头像属于整个账号，所有群和好友都会看到", toggle(data.sync, set("sync"), "切换人格时同步")),
      personas.length
        ? personas.map(({ id, prompt }) => {
            const look = data.looks[id] ?? {};
            const name = h("input", { class: "input", type: "text", maxlength: 60, placeholder: `昵称，留空则用「${id}」`, "aria-label": `${id}的昵称`, oninput: () => change(id, "name", name.value.trim()) });
            name.value = look.name ?? "";
            return row(
              id,
              prompt || "没有写设定",
              h(
                "div",
                { class: "persona-look" },
                this.caps.has("bot_name") && name,
                this.caps.has("bot_avatar") && this.picture(look.avatar ?? "", (ref) => change(id, "avatar", ref)),
              ),
              { stack: true },
            );
          })
        : h("p", { class: "muted" }, "还没有人格，请先在 AstrBot 的「人格设定」里添加。"),
      this.caps.has("bot_avatar") && personas.length > 0 && h("p", { class: "config-hint perm-note" }, "用「设置bot头像」换头像时，会自动记到当时正在用的人格上。"),
    ];
  }

  body_requests() {
    const { detail } = this;
    if (!detail.requests.length) return empty("没有待处理的申请");
    const offline = !this.platform.online || !detail.online;
    const send = (btn, item, action, text) =>
      busy(btn, async () => {
        try {
          const result = await this.api("account/request", { platform_id: detail.platform_id, bot_id: detail.bot_id, flag: item.flag, action, text });
          toast(result.message, /失败|处理过/.test(result.message) ? "error" : "success");
          detail.requests = result.requests;
          this.onsaved?.(detail);
          if (this.detail === detail) this.render();
        } catch (error) {
          toast(error.message, "error");
        }
      });
    return detail.requests.map((item) => {
      const who = `${item.nickname || "未知昵称"}（${item.user_id}）`;
      const where = item.group_id && `${item.group_name || "群"}（${item.group_id}）`;
      const friend = item.kind === "friend";
      // 直接点按钮就处理，想写再写
      const text = h("input", {
        class: "input",
        type: "text",
        maxlength: 100,
        placeholder: friend ? "备注，可不写" : "理由，可不写",
        title: friend ? "同意时设为好友备注，拉黑时记到黑名单里" : "拒绝或拉黑时告诉对方",
        "aria-label": `给 ${who} 的${friend ? "备注" : "理由"}`,
        oninput: () => this.remarks.set(item.flag, text.value),
      });
      text.value = this.remarks.get(item.flag) ?? "";
      const approve = button("同意", { kind: "tonal", small: true, disabled: offline, onclick: () => send(approve, item, "approve", text.value) });
      // 好友申请的接口不支持附带理由
      const refuse = button("拒绝", { small: true, disabled: offline, onclick: () => send(refuse, item, "refuse", friend ? "" : text.value) });
      const ignore = button("忽略", { small: true, title: "只从这里移除，不同意也不拒绝，对方不会收到结果", onclick: () => send(ignore, item, "ignore") });
      const reject = button("拉黑", {
        small: true,
        kind: "text-danger",
        disabled: offline,
        onclick: async () => {
          const target = item.kind === "invite" ? `群 ${where}` : who;
          const effect = { join: "以后申请进这个群会自动拒绝", friend: "以后加好友、拉机器人进群会自动拒绝", invite: "以后邀请机器人进这个群会自动拒绝" }[item.kind];
          if (await confirm("拒绝并拉黑？", `会拉黑 ${target}，${effect}。`, "拉黑", true)) await send(reject, item, "reject", text.value);
        },
      });
      const when = new Date(item.time * 1000).toLocaleString("zh-CN", { hour12: false });
      return h(
        "div",
        { class: "contact-item" },
        h(
          "div",
          { class: "contact-copy" },
          h("div", { class: "config-title" }, h("span", { class: "badge" }, REQUEST_KINDS[item.kind]), item.filtered && h("span", { class: "badge warn", title: "被 QQ 判定为可疑或过滤掉的申请" }, "被拦下"), who),
          h("div", { class: "config-hint" }, [where, item.comment && `验证信息：${item.comment}`, item.source && `来源：${item.source}`, item.note, when].filter(Boolean).join(" · ")),
        ),
        h("div", { class: "contact-actions" }, text, approve, refuse, ignore, reject),
      );
    });
  }

  // ---------- 图片 ----------

  /** 只放一张图片；换图时直接替换。 */
  picture(ref, onchange) {
    return this.images({ images: ref ? [ref] : [] }, (list) => onchange(list[0] ?? ""), true);
  }

  images(data, onchange, single = false) {
    const box = h("div", { class: "images" });
    const file = h("input", { type: "file", accept: "image/png,image/jpeg,image/gif,image/webp,image/bmp", multiple: !single, class: "sr-only", tabIndex: -1, "aria-hidden": "true" });
    const change = (next) => {
      const list = single ? next.slice(-1) : next;
      data.images = list;
      onchange(list);
      draw();
    };
    const send = async (files) => {
      const images = [...files].filter((f) => f.type.startsWith("image/"));
      if (!images.length) return toast("请选择图片文件", "error");
      add.classList.add("busy");
      add.disabled = true;
      for (const item of images) {
        if (item.size > 20 * 1024 * 1024) {
          toast(`${item.name} 超过 20 MB`, "error");
          continue;
        }
        try {
          const { ref, url } = await this.uploadFile("images/upload", item);
          imageCache.set(ref, url);
          if (!data.images.includes(ref)) change([...data.images, ref]);
        } catch (error) {
          toast(`${item.name}：${error.message}`, "error");
        }
      }
      add.classList.remove("busy");
      add.disabled = false;
      return undefined;
    };
    file.addEventListener("change", () => {
      const files = [...file.files];
      file.value = "";
      if (files.length) send(files);
    });
    const add = h("button", { type: "button", class: "image-add", onclick: () => file.click() }, icon("upload", 20), h("span", {}, "上传图片"));
    const link = h("button", { type: "button", class: "image-add", onclick: () => this.askLink(data, change) }, icon("link", 20), h("span", {}, "图片链接"));
    const draw = () => box.replaceChildren(...data.images.map((ref) => this.thumb(ref, () => change(data.images.filter((x) => x !== ref)))), ...(single && data.images.length ? [] : [add, link]), file);
    box.addEventListener("dragover", (event) => {
      event.preventDefault();
      box.classList.add("drop");
    });
    box.addEventListener("dragleave", () => box.classList.remove("drop"));
    box.addEventListener("drop", (event) => {
      event.preventDefault();
      box.classList.remove("drop");
      if (event.dataTransfer.files.length) send(event.dataTransfer.files);
    });
    draw();
    return box;
  }

  thumb(ref, remove) {
    const img = h("img", { alt: "图片预览", referrerpolicy: "no-referrer" });
    const view = h(
      "button",
      {
        type: "button",
        class: "image-view",
        title: "查看大图",
        onclick: () =>
          dialog({
            title: "图片预览",
            width: 560,
            body: h("img", { class: "image-large", src: img.src, alt: "图片预览" }),
            actions: [{ label: "关闭", value: null }],
          }),
      },
      img,
    );
    const el = h("div", { class: "image" }, view, h("button", { type: "button", class: "image-remove", title: "移除", "aria-label": "移除图片", onclick: remove }, icon("close", 14)));
    const fail = (text) => {
      view.disabled = true;
      view.replaceChildren(h("span", { class: "muted" }, text));
    };
    img.addEventListener("error", () => fail("加载失败"));
    if (/^https?:/.test(ref)) img.src = ref;
    else if (imageCache.has(ref)) img.src = imageCache.get(ref);
    else
      this.api("image", { ref })
        .then(({ url }) => {
          imageCache.set(ref, url);
          img.src = url;
        })
        .catch(() => fail("文件丢失"));
    return el;
  }

  async askLink(data, change) {
    const input = h("input", { class: "input", type: "url", placeholder: "https://", "aria-label": "图片链接" });
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") input.closest(".dialog").querySelector(".btn.primary").click();
    });
    const url = await dialog({
      title: "添加图片链接",
      body: [input, h("p", { class: "muted" }, "发送时才会读取，链接失效就发不出图片；长期使用建议直接上传。")],
      actions: [
        { label: "取消", value: null },
        { label: "添加", value: () => input.value.trim(), kind: "primary" },
      ],
    });
    if (url === null) return;
    if (!/^https?:\/\/\S+$/.test(url)) toast("请填写 http 或 https 开头的链接", "error");
    else if (!data.images.includes(url)) change([...data.images, url]);
  }
}
