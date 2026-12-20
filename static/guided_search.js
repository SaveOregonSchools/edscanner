(() => {
  const form = document.querySelector('.guided-wizard');
  if (!form) return;
  const steps = [...form.querySelectorAll('[data-wizard-step]')];
  const progress = [...form.querySelectorAll('[data-progress-step]')];
  let current = 0;
  const show = (index, moveViewport = true) => {
    current = Math.max(0, Math.min(index, steps.length - 1));
    steps.forEach((step, i) => { step.hidden = i !== current; });
    progress.forEach((item, i) => {
      item.classList.toggle('active', i === current);
      item.classList.toggle('complete', i < current);
    });
    if (moveViewport) {
      steps[current].querySelector('textarea, select, input')?.focus({preventScroll: true});
      steps[current].scrollIntoView({behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth', block: 'start'});
    }
  };
  form.querySelectorAll('[data-wizard-next]').forEach((button) => button.addEventListener('click', () => {
    const required = [...steps[current].querySelectorAll('[required]')];
    if (required.some((field) => !field.reportValidity())) return;
    show(current + 1);
  }));
  form.querySelectorAll('[data-wizard-back]').forEach((button) => button.addEventListener('click', () => show(current - 1)));

  const refreshScope = async () => {
    const matchingOutput = document.getElementById('guided-scope-matching-count');
    const plannedOutput = document.getElementById('guided-scope-planned-count');
    matchingOutput.textContent = '…';
    plannedOutput.textContent = '…';
    const params = new URLSearchParams();
    [...form.querySelector('#guided_states').selectedOptions].forEach((option) => params.append('states', option.value));
    [...form.querySelector('#guided_agency_types').selectedOptions].forEach((option) => params.append('agency_types', option.value));
    ['min_enrollment', 'max_enrollment', 'max_districts'].forEach((name) => {
      const value = form.elements[name]?.value;
      if (value) params.set(name, value);
    });
    try {
      const response = await fetch(`${form.dataset.scopeUrl}?${params.toString()}`, {headers: {'Accept': 'application/json'}});
      const data = await response.json();
      matchingOutput.textContent = response.ok ? Number(data.matching_count).toLocaleString() : 'Unavailable';
      plannedOutput.textContent = response.ok ? Number(data.planned_count).toLocaleString() : 'Unavailable';
    } catch (_error) {
      matchingOutput.textContent = 'Unavailable';
      plannedOutput.textContent = 'Unavailable';
    }
  };
  document.getElementById('refresh-guided-scope')?.addEventListener('click', refreshScope);
  show(0, false);
})();
