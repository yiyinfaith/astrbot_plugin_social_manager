// 图片的上传、预览和链接

import { dialog, h, icon, toast } from "./ui.js?v=1.0.10-3";

const imageCache = new Map();

/**
 * 上传图片的控件；data.images 是图片引用的列表，会被直接修改。
 * @param tools { api, upload }
 */
export function imageBox(tools, data, onchange, single = false) {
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
        const { ref, url } = await tools.upload("images/upload", item);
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
  const link = h("button", { type: "button", class: "image-add", onclick: () => askLink(data, change) }, icon("link", 20), h("span", {}, "图片链接"));
  const draw = () => box.replaceChildren(...data.images.map((ref) => thumb(tools, ref, () => change(data.images.filter((x) => x !== ref)))), ...(single && data.images.length ? [] : [add, link]), file);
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

function thumb(tools, ref, remove) {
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
    tools.api("image", { ref })
      .then(({ url }) => {
        imageCache.set(ref, url);
        img.src = url;
      })
      .catch(() => fail("文件丢失"));
  return el;
}

async function askLink(data, change) {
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
