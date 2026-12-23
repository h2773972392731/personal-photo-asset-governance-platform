const hoverBox = document.querySelector("#smb-hover");
const feedback = document.querySelector("#smb-feedback");
let previewRequest;
let previewUrl;
let previewTimer;
let feedbackTimer;

function hidePreview() {
  clearTimeout(previewTimer);
  previewRequest?.abort();
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = null;
  hoverBox.hidePopover?.();
  hoverBox.hidden = true;
  hoverBox.replaceChildren();
}

function placePreview(link, x, y) {
  // 长路径可能换行，以悬停的那一行为锚点。
  const lines = Array.from(link.getClientRects());
  const rect = lines.find(line => y >= line.top && y <= line.bottom) || lines[0];
  if (!rect) return;
  const gap = 12;
  const width = hoverBox.offsetWidth;
  const height = hoverBox.offsetHeight;
  const rightLimit = document.documentElement.clientWidth - width - 6;
  const bottomLimit = document.documentElement.clientHeight - height - 6;
  let left = rect.right + gap;
  let top = (rect.top + rect.bottom - height) / 2;
  if (left > rightLimit) {
    left = rect.left - width - gap;
    if (left < 6) {
      // 两侧都放不下时紧贴当前行，上下择一，保持文字可见。
      left = (x ?? rect.left) - width / 2;
      top = rect.bottom + gap;
      if (top > bottomLimit) top = rect.top - height - gap;
    }
  }
  hoverBox.style.left = Math.max(6, Math.min(left, rightLimit)) + "px";
  hoverBox.style.top = Math.max(6, Math.min(top, bottomLimit)) + "px";
}

function showPreview(link, x, y) {
  hidePreview();
  if (!link.dataset.smbThumb) return;
  const request = new AbortController();
  previewRequest = request;
  previewTimer = setTimeout(async () => {
    const image = new Image();
    image.alt = "";
    const show = (content) => {
      if (request.signal.aborted || !link.isConnected) return;
      hoverBox.replaceChildren(content);
      hoverBox.hidden = false;
      hoverBox.showPopover?.();
      placePreview(link, x, y);
    };
    image.onload = () => show(image);
    image.onerror = () => show("缩略图暂不可用");
    try {
      const response = await fetch(link.dataset.smbThumb, {
        cache: "no-store", signal: request.signal,
      });
      if (!response.ok) {
        const detail = await response.json();
        show(detail.message || "缩略图暂不可用");
        return;
      }
      const blob = await response.blob();
      if (request.signal.aborted) return;
      previewUrl = URL.createObjectURL(blob);
      image.src = previewUrl;
    } catch {
      if (!request.signal.aborted) show("无法读取 Windows 路径");
    }
  }, 140);
}

for (const link of document.querySelectorAll("[data-smb-thumb]")) {
  link.addEventListener("mouseenter", (event) => showPreview(link, event.clientX, event.clientY));
  link.addEventListener("focus", () => showPreview(link));
  link.addEventListener("mouseleave", hidePreview);
  link.addEventListener("blur", hidePreview);
}
for (const link of document.querySelectorAll("[data-smb-copy]")) {
  link.addEventListener("click", async (event) => {
    event.preventDefault();
    clearTimeout(feedbackTimer);
    try {
      await navigator.clipboard.writeText(link.getAttribute("href"));
      feedback.textContent = "已复制 SMB 链接";
    } catch {
      feedback.textContent = "浏览器未允许复制，请右键选择「复制链接地址」。";
    }
    feedbackTimer = setTimeout(() => { feedback.textContent = ""; }, 2800);
  });
}
window.addEventListener("scroll", hidePreview, true);
window.addEventListener("resize", hidePreview);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") hidePreview();
});
