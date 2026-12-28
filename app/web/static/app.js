(() => {
  const body = document.body;
  const toggle = document.querySelector('[data-sidebar-toggle]');
  const close = document.querySelector('[data-sidebar-close]');
  const setSidebar = (open) => {
    body.classList.toggle('sidebar-open', open);
    if (toggle) toggle.setAttribute('aria-expanded', String(open));
  };
  if (toggle) {
    toggle.setAttribute('aria-expanded', 'false');
    toggle.addEventListener('click', () => setSidebar(!body.classList.contains('sidebar-open')));
  }
  if (close) close.addEventListener('click', () => setSidebar(false));
  document.querySelectorAll('.sidebar .nav-link').forEach((link) => {
    link.addEventListener('click', () => setSidebar(false));
  });
  window.addEventListener('resize', () => {
    if (window.innerWidth > 991) setSidebar(false);
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') setSidebar(false);
  });
  document.querySelectorAll('[data-toast-close]').forEach((button) => {
    button.addEventListener('click', () => button.closest('.toast-message')?.remove());
  });

  const fileError = (input) => input.closest('form')?.querySelector('.invalid-feedback');
  const validateFile = (input) => {
    const error = fileError(input);
    const tooLarge = input.files?.[0] && input.files[0].size > 5 * 1024 * 1024;
    input.classList.toggle('is-invalid', Boolean(tooLarge));
    if (error) {
      error.classList.toggle('d-block', Boolean(tooLarge));
      if (tooLarge) error.textContent = 'حداکثر حجم تصویر ۵ مگابایت است.';
    }
    return !tooLarge;
  };
  document.querySelectorAll('input[type="file"]').forEach((input) => {
    input.addEventListener('change', () => validateFile(input));
  });

  document.querySelectorAll('form').forEach((form) => {
    form.addEventListener('submit', (event) => {
      const fileInput = form.querySelector('input[type="file"]');
      if (fileInput && !validateFile(fileInput)) {
        event.preventDefault();
        fileInput.focus();
        return;
      }
      const submit = form.querySelector('[type="submit"], button:not([type])');
      if (submit) {
        submit.setAttribute('aria-busy', 'true');
        submit.classList.add('is-loading');
      }
    });
  });
})();
