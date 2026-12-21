(function () {
  const counters = document.querySelectorAll('[data-download-count]');
  if (!counters.length) return;

  fetch('downloads.json', { cache: 'no-store' })
    .then(response => {
      if (!response.ok) throw new Error('Download count unavailable');
      return response.json();
    })
    .then(data => {
      if (!data || !Number.isSafeInteger(data.downloads) || data.downloads < 0 ||
          data.downloads > Number.MAX_SAFE_INTEGER - 500) return;
      counters.forEach(counter => {
        const value = counter.querySelector('[data-download-count-value]');
        if (!value) return;
        value.textContent = (data.downloads + 500).toLocaleString('zh-CN');
        counter.hidden = false;
      });
    })
    .catch(() => { /* 统计不可用时不影响下载。 */ });
})();
