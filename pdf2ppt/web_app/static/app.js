"use strict";
const $ = id => document.getElementById(id);
const icons = {
  arrow:"M4 12h16m-6-6 6 6-6 6", next:"m9 6 6 6-6 6", prev:"m15 6-6 6 6 6",
  upload:"M4 15v4a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-4M12 16V3m-5 5 5-5 5 5",
  download:"M4 15v4a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-4M12 3v13m-5-5 5 5 5-5",
  help:"M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0M9 9a3 3 0 0 1 6 0c0 2-3 2-3 5m0 3h.01",
  globe:"M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0M2 12h20M12 2Q3 12 12 22Q21 12 12 2",
  file:"M14 2H6q-2 0-2 2v16q0 2 2 2h12q2 0 2-2V8zM14 2v6h6M8 13h8M8 17h6",
  minus:"M5 12h14", plus:"M5 12h14M12 5v14", x:"m6 6 12 12M6 18 18 6",
  fit:"M3 9V4h5M3 15v5h5M21 9V4h-5m5 11v5h-5M8 9h8v6H8Z",
  crop:"M6 2v14q0 2 2 2h14M2 6h14q2 0 2 2v14M10 14l12-12",
  select:"M8 3H4v4m7-4h3m3 0h4v4M4 10v4m0 3v4h4m13-11v2m-10 9h2m1-7 8 3-4 1-1 4z",
  check:"M4 12l5 5L20 6", expand:"M9 3H3v6M3 3l7 7M15 21h6v-6m0 6-7-7",
  shield:"M12 2q5 3 9 3 0 13-9 17Q3 18 3 5q4 0 9-3zm-4 10 3 3 5-6",
  size:"M3 4h18v16H3ZM8 4v4m4-4v2m4-2v4"
};
document.querySelectorAll("[data-icon]").forEach(el => {
  el.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="' + icons[el.dataset.icon] + '"/></svg>';
});

const messages = {
  help:["使用说明","How to use"], lang:["EN","中文"], upload:["上传 PDF","Open PDF"],
  sample:["示例","Demo"], pages:["页面","Pages"], prev:["上一页","Previous page"], next:["下一页","Next page"],
  out:["缩小","Zoom out"], in:["放大","Zoom in"], resetZoom:["适应宽度","Fit width"], fit:["适应整页","Fit page"],
  close:["移除当前文档及其转换结果","Remove document and results"], closeModal:["关闭","Close"],
  drop:["拖放 PDF 到这里","Drop a PDF here"], limit:["未加密的 PDF，最大 50 MB","Unencrypted PDF up to 50 MB"],
  demo:["打开示例文档","Open example"], title:["框选区域","Selection"],clear:["清空","Clear"],
  hint:["在页面上拖动框选图表，拖动边框上的控制点调整范围。","Drag over a figure to select it. Drag the handles to resize."],
  move:["移动选区，可用方向键微调","Move selection with arrow keys"],
  loading:["正在读取 PDF…","Reading PDF…"], enlarge:["放大预览","Enlarge preview"],
  noSelection:["选区预览","Selection preview"], full:["选择整页","Full page"],
  format:["导出格式","Export format"],pptx:["单页幻灯片 · .pptx","One slide · .pptx"],
  convert:["转换为 PPTX","Convert to PPTX"], download:["下载 PPTX","Download PPTX"],
  again:["继续框选","Select another region"],done:["已完成，点击预览对比原图","Ready. Click preview to compare."],
  privacy:["在当前服务器处理，不调用外部模型","Processed on this server without external AI services"],
  original:["原始选区","Original selection"], reconstructed:["PowerPoint 回渲","PowerPoint preview"],
  preview:["查看预览","Preview"],help1:["上传 PDF 或直接拖入文件，选择论文所在页。","Upload or drop a PDF and choose a page."],
  help2:["拖动框选图表。可移动选区、拉动控制点，或用方向键微调。按 Esc 清空。","Drag to select. Move or resize the selection and use arrow keys to nudge. Esc clears it."],
  help3:["点击转换，完成后点开右侧预览对照原图，下载 PPTX。","Convert, open the preview to compare both versions, then download the slide."],
  limits:["最多 50 MB、500 页。PDF 中的文字和矢量图会尽量转成可编辑对象。扫描件保留为图片，不做 OCR。","Up to 50 MB and 500 pages. Text and vectors are reconstructed where possible. Scans remain images. No OCR."],
  cleanup:["使用工具栏的 × 删除当前文档和结果。替换文档前请先下载结果。","Use × to delete the document and its results. Download before opening another PDF."],
  queued:["等待转换…","Queued…"],cropping:["正在裁剪页面…","Cropping…"],
  extracting:["正在提取文字与图形…","Extracting objects…"],reconstructing:["正在生成幻灯片和预览…","Rendering slide…"],
  size:["文件超过 50 MB","File exceeds 50 MB"],encrypted:["请上传未加密的 PDF","Choose an unencrypted PDF"],
  page_count:["请上传 1 至 500 页的 PDF","Choose a PDF with 1–500 pages"],
  invalid_pdf:["无法读取文件，请上传有效的 PDF","Please choose a valid PDF"],
  page_size:["这页无法预览，请尝试另一页","Could not display this page. Try another."],
  bounds:["选区太小或过于狭长，请调整边界","Selection is too small or narrow. Adjust the edges."],
  too_large:["选区太大，请缩小后重试","Choose a smaller region"],
  expired:["文档已过期，请重新上传","Document expired. Please reopen."],
  busy:["转换任务繁忙，请稍后重试","Busy. Try again in a moment."],
  timeout:["转换超时，请缩小选区后重试","Timed out. Try a smaller selection."],
  missing_office:["未找到 LibreOffice，请检查安装配置","LibreOffice not found. Check your installation."],
  error:["转换失败，请调整选区后重试","Conversion failed. Adjust the selection and retry."],
  network:["无法连接服务，请检查连接后重试","Service unreachable. Check your connection."],
  confirm:["移除当前文档及转换结果？未下载的文件将无法恢复。","Delete this PDF and its results? Download your files first."],
  confirmChange:["将关闭当前结果，已下载的文件不受影响。继续？","Close this result? Downloaded files will be kept."],
  switching:["请等待转换完成","Please wait for the current job."],
};
let lang = localStorage.getItem("figureslide_language") || (navigator.language.startsWith("zh") ? "zh" : "en");
const t = key => (messages[key] || messages.error)[lang === "zh" ? 0 : 1];
function localize() {
  document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
  document.querySelectorAll("[data-t]").forEach(e => e.textContent = t(e.dataset.t));
  document.querySelectorAll("[data-label]").forEach(e => {
    e.title = t(e.dataset.label);
    e.setAttribute("aria-label", e.title);
  });
}
$("lang").onclick = () => {
  lang = lang === "zh" ? "en" : "zh";
  localStorage.setItem("figureslide_language", lang);
  localize();
  update();
};
$("help").onclick = () => $("manual").showModal();
document.querySelectorAll("[data-close]").forEach(b => b.onclick = () => b.closest("dialog").close());

const paper = $("paper"), box = $("box"), view = $("viewport"), canvas = $("crop");
let doc = null, page = 1, scale = 1, mode = "width", width = 0, height = 0;
let bbox = null, drag = null, imageURL = null, pageRequest = 0, loading = false;
let state = "", failed = "", timer, observer, noticeTimer;
const clamp = (v, min = 0, max = 1) => Math.min(max, Math.max(min,v));
const path = (suffix = "") => "./api/docs/" + doc.id + suffix;
const busy = () => Boolean(state && state !== "done");
const locked = () => busy() || loading;
function notice(key) {
  $("notice").textContent = t(key);
  $("notice").hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => $("notice").hidden = true, 4200);
}
async function api(url, options = {}) {
  const response = await fetch(url, {headers:{"X-FigureSlide":"1"}, ...options});
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw Error(body.error || (response.status === 413 ? "size" : "network"));
  }
  return response;
}
const errorKey = e => Object.hasOwn(messages,e.message) ? e.message : "network";

function update() {
  const done = state === "done";
  $("blank").hidden = Boolean(doc) || loading;
  $("loading").hidden = !loading;
  $("open").disabled = locked();
  $("prev").disabled = locked() || !doc || page <= 1;
  $("next").disabled = locked() || !doc || page >= doc.pages;
  $("number").disabled = locked() || !doc;
  $("number").value = doc ? page : "–";
  $("total").textContent = "/ " + (doc ? doc.pages : "–");
  $("pageCount").textContent = doc ? doc.pages : 0;
  $("filename").textContent = doc ? doc.name : "";
  $("filename").title = $("filename").textContent;
  $("sample").hidden = !doc?.bbox;
  ["in","out","fit","percent","remove","all"].forEach(id => $(id).disabled = locked() || !doc || (paper.hidden && id !== "remove"));
  $("clear").disabled = locked() || !bbox;
  $("convert").disabled = locked() || !bbox;
  $("convert").hidden = done || busy();
  $("download").hidden = $("success").hidden = $("again").hidden = !done;
  $("progress").hidden = !busy();
  $("stage").textContent = busy() ? t(state) : "";
  $("failure").hidden = !failed;
  if (failed) $("failure").textContent = t(failed);
  $("preview").disabled = !bbox;
  $("noSelection").hidden = Boolean(bbox);
  canvas.hidden = !bbox || done;
  $("render").hidden = !done;
  paper.style.pointerEvents = locked() ? "none" : "";
  paper.style.touchAction = locked() ? "auto" : "";
  draw();
}

function draw() {
  box.hidden = !bbox;
  if (!bbox) {
    $("size").textContent = "—";
    return;
  }
  const [a,b,c,d] = bbox;
  Object.assign(box.style, {left:a*100+"%",top:b*100+"%",width:(c-a)*100+"%",height:(d-b)*100+"%"});
  const label = Math.round(width*(c-a))+" × "+Math.round(height*(d-b))+" pt";
  $("measure").textContent = $("size").textContent = label;
  $("measure").hidden = b*paper.clientHeight < 34;
  const image = $("page"), w = image.naturalWidth, h = image.naturalHeight;
  canvas.width = Math.max(1, Math.round(w * (c-a)));
  canvas.height = Math.max(1, Math.round(h * (d-b)));
  if (c > a && d > b && w)
    canvas.getContext("2d").drawImage(image, a*w,b*h,(c-a)*w,(d-b)*h,0,0,canvas.width,canvas.height);
}
function change(next) {
  bbox = next;
  failed = state = "";
  update();
}
function fit() {
  if (!width || paper.hidden) return;
  const style = getComputedStyle($("pad"));
  const available = view.clientWidth - 2 * parseFloat(style.paddingLeft);
  const full = (view.clientHeight-parseFloat(style.paddingTop)-parseFloat(style.paddingBottom))/height;
  if (mode === "width") scale = Math.min(available/width,1.45);
  if (mode === "page") scale = Math.min(full,available/width);
  paper.style.width = Math.round(scale*width)+"px";
  $("percent").textContent = Math.round(scale*100)+"%";
  draw();
}
new ResizeObserver(fit).observe(view);
function zoom(action) {
  const before = scale;
  mode = typeof action === "string" ? action : "manual";
  if (mode === "manual") scale = clamp(scale*action, .1, Math.max(4, 2600/width));
  fit();
  view.scrollTop = (view.scrollTop + view.clientHeight/2)*scale/before - view.clientHeight/2;
  view.scrollLeft = Math.max(0,(view.scrollWidth - view.clientWidth)/2);
}
$("fit").onclick = () => zoom("page");
$("percent").onclick = () => zoom("width");
$("out").onclick = () => zoom(1/1.2);
$("in").onclick = () => zoom(1.2);
$("clear").onclick = () => change(null);
$("again").onclick = () => change(null);
$("all").onclick = () => change([0,0,1,1]);
$("preview").onclick = () => {
  $("largeSource").src = canvas.toDataURL();
  $("renderPane").hidden = state !== "done";
  if (state === "done") $("largeResult").src = $("render").src;
  $("compare").showModal();
};

function thumbnails() {
  observer?.disconnect();
  $("thumbs").replaceChildren();
  if (!doc) return;
  observer = new IntersectionObserver(entries => {
    for (const e of entries) if (e.isIntersecting) {
      observer.unobserve(e.target);
      e.target.src = e.target.dataset.src;
    }
  }, {root:$("thumbs"), rootMargin:"100px"});
  for (let n=1; n<=doc.pages; n++) {
    const button = document.createElement("button"), img = new Image();
    button.className = "thumb";
    img.alt = "";
    img.dataset.src = path("/pages/"+n+"?thumb=1");
    button.append(img, String(n));
    button.onclick = () => go(n);
    $("thumbs").append(button);
    observer.observe(img);
  }
}
async function go(n, first=false) {
  if (!doc || busy() || (loading && !first) || !Number.isInteger(n) || n<1 || n>doc.pages) return;
  if (!first && page === n && !paper.hidden) return;
  if (!first && state === "done" && !confirm(t("confirmChange"))) return;
  const ticket = ++pageRequest;
  page = n;
  paper.hidden = loading = true;
  change(null);
  $("thumbs").querySelector(".active")?.classList.remove("active");
  const active = $("thumbs").children[n-1];
  active.classList.add("active");
  active.scrollIntoView({block:"nearest"});
  try {
    const r = await api(path("/pages/"+n));
    const url = URL.createObjectURL(await r.blob());
    const img = new Image();
    img.src = url;
    await img.decode();
    if (ticket !== pageRequest) { URL.revokeObjectURL(url); return; }
    if (imageURL) URL.revokeObjectURL(imageURL);
    imageURL = url;
    width = +r.headers.get("X-Width-Pt");
    height = +r.headers.get("X-Height-Pt");
    $("page").src = url;
    await $("page").decode();
    if (ticket !== pageRequest) return;
    paper.hidden = false;
    mode = "width";
    fit();
    view.scrollTo(0,0);
    if (doc.bbox && n === 1) bbox = doc.bbox.slice();
  } catch(e) {
    if (ticket === pageRequest) notice(errorKey(e));
  } finally {
    if (ticket === pageRequest) { loading = false; update(); }
  }
}
$("prev").onclick = () => go(page-1);
$("next").onclick = () => go(page+1);
$("number").onchange = e => {
  const value = Number(e.target.value);
  e.target.value = page;
  go(value);
};
$("number").onfocus = e => e.target.select();
$("number").onkeydown = e => { if (e.key === "Enter") e.target.blur(); };

async function openDocument(file) {
  if (locked()) return notice("switching");
  if (file?.size > 50*1024*1024) return notice("size");
  if (state === "done" && !confirm(t("confirm"))) return;
  loading = true;
  update();
  const old = doc && path();
  const body = new FormData();
  if (file) body.append("file", file);
  try {
    const r = await api("./api/docs"+(file ? "" : "?demo=1"), {method:"POST",body});
    doc = await r.json();
    state = "";
    if (old) api(old,{method:"DELETE"}).catch(()=>{});
    thumbnails();
    await go(1, true);
  } catch(e) {
    loading = false;
    update();
    notice(errorKey(e));
  }
}
$("open").onclick = $("browse").onclick = () => $("file").click();
$("file").onchange = e => {
  const file = e.target.files[0];
  e.target.value = "";
  if (file) openDocument(file);
};
$("demo").onclick = () => openDocument();
$("remove").onclick = async () => {
  if (!doc || ((!doc.bbox || state === "done") && !confirm(t("confirm")))) return;
  try { await api(path(),{method:"DELETE"}); }
  catch(e) { if (e.message !== "expired") return notice(errorKey(e)); }
  if (imageURL) URL.revokeObjectURL(imageURL);
  imageURL = doc = null;
  paper.hidden = true;
  $("page").removeAttribute("src");
  thumbnails();
  change(null);
};
window.addEventListener("dragover",e=>{
  e.preventDefault();
  if (e.dataTransfer.types.includes("Files")) $("drop").hidden = false;
});
window.addEventListener("dragleave",e=>{ if (!e.relatedTarget) $("drop").hidden=true; });
window.addEventListener("drop",e=>{
  e.preventDefault();
  $("drop").hidden = true;
  if (e.dataTransfer.files[0]) openDocument(e.dataTransfer.files[0]);
});

function point(e) {
  const rect = paper.getBoundingClientRect();
  return [clamp((e.clientX-rect.left)/rect.width),clamp((e.clientY-rect.top)/rect.height)];
}
function moveBox([a,b,c,d],dx,dy) {
  dx = clamp(dx,-a,1-c);
  dy = clamp(dy,-b,1-d);
  return [clamp(a+dx),clamp(b+dy),clamp(c+dx),clamp(d+dy)];
}
paper.addEventListener("pointerdown",e=>{
  if (e.button || !e.isPrimary || locked()) return;
  e.preventDefault();
  const [x,y] = point(e);
  const kind = e.target.dataset.grip || (box.contains(e.target) ? "move" : "draw");
  drag = {x,y,kind,orig:bbox,id:e.pointerId,changed:false};
  paper.setPointerCapture(e.pointerId);
});
paper.addEventListener("pointermove",e=>{
  if (!drag || drag.id !== e.pointerId) return;
  const [x,y] = point(e), {orig,kind} = drag;
  const dx = x-drag.x, dy = y-drag.y;
  if (!drag.changed && Math.abs(dx)*paper.clientWidth + Math.abs(dy)*paper.clientHeight < 2) return;
  if (!drag.changed) { state = failed = ""; drag.changed=true; }
  if (kind === "move") {
    bbox = moveBox(orig,dx,dy);
  } else {
    let [a,b,c,d] = kind === "draw" ? [drag.x,drag.y,x,y] : orig;
    if (kind !== "draw") {
      if (kind.includes("w")) a=x;
      if (kind.includes("e")) c=x;
      if (kind.includes("n")) b=y;
      if (kind.includes("s")) d=y;
    }
    bbox = [Math.min(a,c),Math.min(b,d),Math.max(a,c),Math.max(b,d)];
  }
  update();
});
function endDrag(e) {
  if (!drag || e.pointerId !== drag.id) return;
  if (drag.changed && (e.type === "pointercancel" ||
      (bbox[2]-bbox[0])*width < 6 || (bbox[3]-bbox[1])*height < 6)) {
    bbox = drag.orig;
    notice("bounds");
  }
  drag = null;
  update();
  if (bbox) box.focus({preventScroll:true});
}
paper.addEventListener("pointerup",endDrag);
paper.addEventListener("pointercancel",endDrag);
window.addEventListener("keydown",e=>{
  if (locked() || !bbox || e.target.tagName === "INPUT" || document.querySelector("dialog[open]")) return;
  if (e.key === "Escape") return change(null);
  const dirs = {ArrowLeft:[-1,0],ArrowRight:[1,0],ArrowUp:[0,-1],ArrowDown:[0,1]};
  if (e.key in dirs && document.activeElement === box) {
    e.preventDefault();
    const [dx,dy] = dirs[e.key], step = e.shiftKey ? 5 : 1;
    change(moveBox(bbox,dx*step/width,dy*step/height));
  }
});
const wait = ms => new Promise(resolve=>setTimeout(resolve,ms));
$("convert").onclick = async () => {
  if (!bbox || locked()) return;
  failed = "";
  state = "queued";
  const start = Date.now();
  $("clock").textContent = "0s";
  timer = setInterval(()=> $("clock").textContent = Math.floor((Date.now()-start)/1000)+"s",1000);
  update();
  try {
    const response = await api(path("/jobs"), {
      method:"POST", headers:{"Content-Type":"application/json","X-FigureSlide":"1"},
      body:JSON.stringify({page,bbox})
    });
    const {job} = await response.json();
    let retries = 0;
    while (true) {
      await wait(900);
      let result;
      try {
        result = await (await api(path())).json();
        retries = 0;
      } catch(e) {
        if (e.message === "expired" || ++retries > 5) throw e;
        continue;
      }
      if (result.job !== job) throw Error("expired");
      if (result.state === "error") throw Error(["bounds","too_large","timeout"].includes(result.error) ? result.error : "error");
      state = result.state;
      if (state === "done") {
        $("render").src = path("/jobs/"+job+"/final.png");
        $("download").href = path("/jobs/"+job+"/final.pptx");
        await $("render").decode().catch(()=>{});
        break;
      }
      update();
    }
  } catch(e) {
    state = "";
    failed = errorKey(e);
  } finally {
    clearInterval(timer);
    update();
  }
};
localize();
openDocument();
