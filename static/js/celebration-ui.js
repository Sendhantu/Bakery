(() => {
  const bar = document.querySelector('.mobile-order-bar');
  if (bar) {
    const observer = new MutationObserver(() => {
      bar.querySelectorAll('[data-money-source]').forEach(mirror => {
        const source = document.getElementById(mirror.dataset.moneySource);
        if (source) mirror.textContent = source.textContent.trim();
      });
      bar.querySelectorAll('[data-mirror-visible]').forEach(mirror => {
        const source = document.getElementById(mirror.dataset.mirrorVisible);
        mirror.hidden = !source || getComputedStyle(source).display === 'none';
      });
    });
    bar.querySelectorAll('[data-money-source], [data-mirror-visible]').forEach(mirror => {
      const source = document.getElementById(mirror.dataset.moneySource || mirror.dataset.mirrorVisible);
      if (!source) return;
      if (mirror.dataset.moneySource) mirror.textContent = source.textContent.trim();
      if (mirror.dataset.mirrorVisible) mirror.hidden = getComputedStyle(source).display === 'none';
      observer.observe(source, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ['style', 'hidden', 'class'] });
    });
  }

  const sendForm = async form => {
    const response = await fetch(form.action, {
      method: 'POST',
      body: new FormData(form),
      headers: { Accept: 'application/json' },
    });
    const data = response.headers.get('content-type')?.includes('application/json')
      ? await response.json() : {};
    if (!response.ok || !data.ok) throw new Error(data.message || 'Could not save. Please try again.');
    return data;
  };

  const editors = [...document.querySelectorAll('[data-message-editor]')];
  editors.forEach(editor => {
    const form = document.getElementById(editor.dataset.messageEditor);
    const status = editor.querySelector('[data-cake-save-status]');
    const fields = [...editor.querySelectorAll('input[name="cake_message"]')];
    const buttons = [...editor.querySelectorAll('button[type="submit"]')];
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (editor.dataset.saving) return;
      editor.dataset.saving = 'true';
      buttons.forEach(button => { button.disabled = true; });
      const focusedSummary = event.submitter?.closest('details')?.querySelector('summary');
      status.textContent = 'Saving message…';
      try {
        const saved = await sendForm(form);
        saved.messages.forEach((message, index) => {
          const field = fields[index];
          const row = field.closest('details');
          field.defaultValue = message;
          field.value = message;
          row.querySelector('[data-saved-wording]').textContent = message || 'No message added';
          row.open = false;
        });
        status.textContent = 'Cake messages saved.';
        focusedSummary?.focus();
      } catch (error) {
        status.textContent = error.message;
      } finally {
        delete editor.dataset.saving;
        buttons.forEach(button => { button.disabled = false; });
      }
    });
  });
  document.querySelector('#checkout-form')?.addEventListener('submit', event => {
    const unfinished = editors.find(editor => editor.dataset.saving ||
      [...editor.querySelectorAll('input[name="cake_message"]')].some(field => field.value !== field.defaultValue));
    if (!unfinished) return;
    event.preventDefault();
    const dirty = [...unfinished.querySelectorAll('input[name="cake_message"]')]
      .find(field => field.value !== field.defaultValue);
    if (dirty) {
      dirty.closest('details').open = true;
      dirty.focus();
    }
    unfinished.querySelector('[data-cake-save-status]').textContent = unfinished.dataset.saving
      ? 'Cake messages are still saving.' : 'Save your cake message before placing the order.';
  });

  document.querySelectorAll('[data-copy-design]').forEach(form => {
    const button = form.querySelector('button');
    const card = form.closest('.saved-design-card');
    const status = card.querySelector('[data-share-status]');
    const fallback = card.querySelector('[data-share-fallback]');
    form.addEventListener('submit', async event => {
      event.preventDefault();
      button.disabled = true;
      try {
        const url = button.dataset.shareUrl || (await sendForm(form)).url;
        button.dataset.shareUrl = url;
        try {
          await navigator.clipboard.writeText(url);
          status.textContent = 'Share link copied.';
        } catch {
          fallback.value = url;
          fallback.hidden = false;
          fallback.focus();
          fallback.select();
          status.textContent = 'Copy the selected link to share this design.';
        }
      } catch (error) {
        status.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
  });

  const viewer = document.querySelector('#review-photo-dialog');
  if (viewer && typeof viewer.showModal === 'function') {
    const track = viewer.querySelector('.review-photo-slides');
    const slides = [...track.querySelectorAll('figure')];
    const controls = [...viewer.querySelectorAll('[data-photo-direction]')];
    const getIndex = () => Math.round(track.scrollLeft / Math.max(track.clientWidth, 1));
    const goTo = (index, behavior = 'auto') => {
      const target = Math.min(Math.max(index, 0), slides.length - 1);
      track.scrollTo({ left: track.clientWidth * target, behavior });
    };
    const updateControls = () => {
      controls.forEach(button => {
        const index = getIndex();
        button.disabled = index + Number(button.dataset.photoDirection) < 0 ||
          index + Number(button.dataset.photoDirection) >= slides.length;
      });
    };
    document.querySelectorAll('[data-review-photo]').forEach(link => {
      link.addEventListener('click', event => {
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        viewer.showModal();
        goTo(Number(link.dataset.reviewPhoto));
        updateControls();
      });
    });
    track.addEventListener('scroll', updateControls, { passive: true });
    controls.forEach(button => button.addEventListener('click', () => {
      goTo(getIndex() + Number(button.dataset.photoDirection));
    }));
    viewer.addEventListener('keydown', event => {
      if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
      event.preventDefault();
      goTo(getIndex() + (event.key === 'ArrowRight' ? 1 : -1));
    });
  }
})();
