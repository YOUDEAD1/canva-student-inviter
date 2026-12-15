"use strict";

const domainSelect = document.getElementById("domainSelect");
const downloadBtn = document.getElementById("downloadBtn");
const copyBtn = document.getElementById("copyBtn");
const copySessionIdBtn = document.getElementById("copySessionIdBtn");
const statusBox = document.getElementById("statusBox");

let currentCookies = [];

function setStatus(message, kind = "") {
  statusBox.textContent = message;
  statusBox.className = kind ? `status ${kind}` : "status";
}

function serializeCookie(cookie) {
  const obj = {
    name: cookie.name,
    value: cookie.value,
    domain: cookie.domain,
    path: cookie.path || "/",
    secure: Boolean(cookie.secure),
    httpOnly: Boolean(cookie.httpOnly),
    sameSite: cookie.sameSite || "unspecified"
  };
  if (typeof cookie.expirationDate === "number" && cookie.expirationDate > 0) {
    obj.expirationDate = cookie.expirationDate;
  }
  return obj;
}

async function refreshCookies() {
  const domain = domainSelect.value;
  copySessionIdBtn.classList.add("hidden");
  downloadBtn.disabled = true;
  copyBtn.disabled = true;

  try {
    const raw = await chrome.cookies.getAll({ domain });
    currentCookies = raw.map(serializeCookie);

    if (currentCookies.length === 0) {
      setStatus(`لا توجد كوكيز مسجلة لـ ${domain}. سجّل دخولك في الموقع أولاً.`, "warn");
      return;
    }

    downloadBtn.disabled = false;
    copyBtn.disabled = false;

    const sessionCookie = currentCookies.find((c) => c.name === "sessionid");
    if (domain === "instagram.com" && sessionCookie) {
      copySessionIdBtn.classList.remove("hidden");
    }

    setStatus(`جاهز: تم العثور على ${currentCookies.length} كوكي لـ ${domain}.`, "ok");
  } catch (err) {
    setStatus(`تعذر قراءة الكوكيز: ${err.message}`, "err");
  }
}

downloadBtn.addEventListener("click", async () => {
  if (!currentCookies.length) return;
  const domain = domainSelect.value;
  const filename = domain === "canva.com" ? "canva_cookies.json" : "instagram_cookies.json";
  const payload = JSON.stringify(currentCookies, null, 2);
  const dataUrl = "data:application/json;charset=utf-8," + encodeURIComponent(payload);

  try {
    if (chrome.downloads && chrome.downloads.download) {
      await chrome.downloads.download({
        url: dataUrl,
        filename,
        saveAs: false
      });
      setStatus(`تم تنزيل ${filename} (${currentCookies.length} كوكي).`, "ok");
      return;
    }
  } catch (err) {
    setStatus(`فشل تنزيل chrome.downloads: ${err.message}`, "err");
    return;
  }

  const blob = new Blob([payload], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1500);
  setStatus(`تم تنزيل ${filename} (${currentCookies.length} كوكي).`, "ok");
});

copyBtn.addEventListener("click", async () => {
  if (!currentCookies.length) return;
  try {
    const payload = JSON.stringify(currentCookies, null, 2);
    await navigator.clipboard.writeText(payload);
    setStatus(`تم نسخ ${currentCookies.length} كوكي إلى الحافظة.`, "ok");
  } catch (err) {
    setStatus(`فشل النسخ للحافظة: ${err.message}`, "err");
  }
});

copySessionIdBtn.addEventListener("click", async () => {
  const sessionCookie = currentCookies.find((c) => c.name === "sessionid");
  if (!sessionCookie) return;
  try {
    await navigator.clipboard.writeText(sessionCookie.value);
    setStatus("تم نسخ قيمة sessionid إلى الحافظة.", "ok");
  } catch (err) {
    setStatus(`فشل نسخ sessionid: ${err.message}`, "err");
  }
});

domainSelect.addEventListener("change", refreshCookies);
document.addEventListener("DOMContentLoaded", refreshCookies);
