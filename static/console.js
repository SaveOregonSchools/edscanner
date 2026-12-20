// Keep the native disclosure controls usable without JavaScript.
(() => {
  for (const menu of document.querySelectorAll('.user-menu, .help-popover')) {
    document.addEventListener('click', event => {
      if (!menu.contains(event.target)) menu.open = false;
    });
    document.addEventListener('keydown', event => {
      if (event.key !== 'Escape' || !menu.open) return;
      menu.open = false;
      menu.querySelector('summary').focus();
    });
  }
})();
