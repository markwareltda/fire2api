const form = document.querySelector('#generator')
const quantity = document.querySelector('#quantity')
const list = document.querySelector('#values')
const feedback = document.querySelector('#feedback')
const copyAll = document.querySelector('#copy-all')

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text)
    feedback.textContent = text.includes('\n') ? 'UUIDs copiados.' : 'UUID copiado.'
  } catch {
    feedback.textContent = 'Selecione o código e copie manualmente.'
  }
}

function generate() {
  if (!window.crypto?.randomUUID) {
    feedback.textContent = 'Abra esta página em HTTPS para gerar UUIDs.'
    return
  }
  const ids = Array.from({ length: quantity.valueAsNumber }, () => crypto.randomUUID())
  feedback.textContent = ''
  list.replaceChildren()
  ids.forEach((id, i) => {
    const row = document.createElement('li')
    const code = document.createElement('code')
    code.textContent = id
    const button = document.createElement('button')
    button.type = 'button'
    button.textContent = 'Copiar'
    button.setAttribute('aria-label', 'Copiar UUID ' + (i + 1))
    button.addEventListener('click', () => copy(id))
    row.append(code, button)
    list.append(row)
  })
  copyAll.hidden = ids.length < 2
  copyAll.onclick = () => copy(ids.join('\n'))
}

form.addEventListener('submit', event => {
  event.preventDefault()
  generate()
})
generate()
