// Keep the complete linked directory usable without scripts or browser storage.
(() => {
  const directory = document.querySelector('.module-columns');
  const search = document.querySelector('#module-search');
  const filters = document.querySelectorAll('[data-filter]');
  const picker = document.querySelector('.category-picker');
  const modes = document.querySelectorAll('[data-view]');
  const viewKey = 'edscanner.directory.view';
  const normalize = text => text.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
  const groups = [...directory.querySelectorAll('[data-group]')].map(section => ({
    section,
    items: [...section.querySelectorAll('.module-button')].map(link => ({
      link, text: normalize(section.querySelector('h2').textContent + ' ' + link.textContent + ' ' + link.dataset.keywords)
    }))
  }));
  let category = 'all';

  function update() {
    const words = normalize(search.value).split(' ');
    let count = 0;
    for (const {section, items} of groups) {
      const selected = category === 'all' || section.dataset.group === category;
      let visible = 0;
      for (const {link, text} of items) {
        link.hidden = !selected || !words.every(word => text.includes(word));
        if (!link.hidden) visible++;
      }
      section.hidden = !visible;
      count += visible;
    }
    picker.value = category;
    for (const button of filters) {
      button.setAttribute('aria-pressed', button.dataset.filter === category);
    }
    document.querySelector('#match-count').textContent = count + (count === 1 ? ' module' : ' modules');
    document.querySelector('.empty-state').hidden = count > 0;
  }

  function setView(mode) {
    directory.classList.toggle('list-view', mode === 'list');
    for (const button of modes) button.setAttribute('aria-pressed', button.dataset.view === mode);
  }

  for (const button of modes) {
    button.addEventListener('click', () => {
      setView(button.dataset.view);
      try { localStorage.setItem(viewKey, button.dataset.view); } catch { /* Private browsing. */ }
    });
  }
  for (const button of filters) {
    button.addEventListener('click', () => {
      category = button.dataset.filter;
      update();
    });
  }
  search.addEventListener('input', update);
  picker.addEventListener('change', () => {
    category = picker.value;
    update();
  });
  document.querySelector('#reset-directory').addEventListener('click', () => {
    search.value = '';
    category = 'all';
    update();
    search.focus();
  });
  document.addEventListener('keydown', event => {
    if (event.ctrlKey || event.metaKey || event.altKey || event.isComposing) return;
    if (event.key === '/' && event.target !== search) {
      event.preventDefault();
      search.select();
    } else if (event.key === 'Enter' && event.target === search) {
      directory.querySelector('.module-button:not([hidden])')?.click();
    }
  });

  try { if (localStorage.getItem(viewKey) === 'list') setView('list'); } catch { /* Use grid. */ }
  document.querySelector('.directory-controls').hidden = false;
  document.querySelector('.search-box').hidden = false;
  window.addEventListener('pageshow', update);
  update();
})();
