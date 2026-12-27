(function () {
  "use strict";

  const form = document.getElementById("download-form");
  const qualityGroup = document.getElementById("quality-group");
  const qualitySelect = document.getElementById("quality");
  const audioGroup = document.getElementById("audio-group");
  const audioSelect = document.getElementById("audio_format");
  const submitBtn = document.getElementById("submit-btn");
  const statusBanner = document.getElementById("status-banner");
  const serverError = document.getElementById("server-error");
  const tokenInput = document.getElementById("download-token");
  const cookiesInput = document.getElementById("cookies_file");
  const modeInputs = document.querySelectorAll('input[name="mode"]');

  let pollTimer = null;

  function selectedMode() {
    const checked = document.querySelector('input[name="mode"]:checked');
    return checked ? checked.value : "both";
  }

  function syncModeFields() {
    const isAudio = selectedMode() === "audio";
    qualityGroup.hidden = isAudio;
    qualitySelect.disabled = isAudio;
    audioGroup.hidden = !isAudio;
    audioSelect.disabled = !isAudio;
  }

  function readCookie(name) {
    const prefix = name + "=";
    const parts = document.cookie.split(";");
    for (let i = 0; i < parts.length; i += 1) {
      const item = parts[i].trim();
      if (item.startsWith(prefix)) {
        return item.slice(prefix.length);
      }
    }
    return "";
  }

  function clearCookie(name) {
    document.cookie = name + "=; Max-Age=0; Path=/; SameSite=Lax";
  }

  function newToken() {
    if (window.crypto && window.crypto.getRandomValues) {
      const bytes = new Uint8Array(8);
      window.crypto.getRandomValues(bytes);
      return Array.from(bytes, function (b) {
        return b.toString(16).padStart(2, "0");
      }).join("");
    }
    return String(Date.now()) + String(Math.floor(Math.random() * 1e6));
  }

  function showStatus(text) {
    statusBanner.textContent = text;
    statusBanner.hidden = false;
  }

  function stopPolling() {
    if (pollTimer !== null) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  modeInputs.forEach(function (input) {
    input.addEventListener("change", syncModeFields);
  });

  form.addEventListener("submit", function () {
    const urlInput = document.getElementById("url");
    if (!urlInput.value.trim()) {
      return;
    }

    if (serverError) {
      serverError.hidden = true;
    }

    const token = tokenInput.value || newToken();
    tokenInput.value = token;
    clearCookie("dl_done");

    submitBtn.disabled = true;
    submitBtn.textContent = "Preparing Download...";
    showStatus("Fetching media with yt-dlp. Your download will start automatically when ready.");

    stopPolling();
    pollTimer = window.setInterval(function () {
      if (readCookie("dl_done") === token) {
        clearCookie("dl_done");
        stopPolling();
        submitBtn.disabled = false;
        submitBtn.textContent = "Download Media";
        tokenInput.value = newToken();
        if (cookiesInput) {
          cookiesInput.value = "";
        }
        showStatus("Download started. Server temporary files, cookies, and cache are cleared immediately.");
      }
    }, 400);
  });

  syncModeFields();
})();
