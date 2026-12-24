const examples = [...document.querySelectorAll('.switches a')]
const panels = examples.map(link => document.querySelector(link.hash))
const english = document.documentElement.lang === 'en'

function showExample(index) {
  examples.forEach((link, i) => {
    if (i === index) link.setAttribute('aria-current', 'step')
    else link.removeAttribute('aria-current')
    panels[i].hidden = i !== index
  })
}

examples.forEach((link, i) => {
  link.setAttribute('aria-controls', panels[i].id)
  link.addEventListener('click', event => {
    event.preventDefault()
    showExample(i)
    if (matchMedia('(max-width: 55rem)').matches) {
      panels[i].scrollIntoView({block: 'nearest'})
    }
  })
  const button = panels[i].querySelector('button')
  const code = panels[i].querySelector('code')
  const label = button.lastChild
  const original = label.textContent
  let timer
  button.hidden = false
  button.setAttribute('aria-live', 'polite')
  button.addEventListener('click', async () => {
    clearTimeout(timer)
    try {
      await navigator.clipboard.writeText(code.textContent)
      label.textContent = english ? 'Copied' : 'Copiado'
    } catch {
      const range = document.createRange()
      range.selectNodeContents(code)
      const selection = window.getSelection()
      selection.removeAllRanges()
      selection.addRange(range)
      label.textContent = english ? 'Selected' : 'Selecionado'
    }
    timer = setTimeout(() => { label.textContent = original }, 2000)
  })
})

function readHash() {
  const index = examples.findIndex(link => link.hash === location.hash)
  if (index >= 0) showExample(index)
}
showExample(0)
readHash()
window.addEventListener('hashchange', readHash)
window.addEventListener('keydown', event => {
  if (event.key === 'Escape' && location.hash === '#navigation') {
    location.replace('#main')
    document.querySelector('.menu').focus()
  }
})
