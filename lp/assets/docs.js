const chapters = document.querySelector('#chapters')
const mobile = matchMedia('(max-width: 52rem)')
const fitChapters = () => { chapters.open = !mobile.matches }
fitChapters()
mobile.addEventListener('change', fitChapters)

const box = chapters.querySelector('search')
const input = box.querySelector('input')
const status = box.querySelector('[role=status]')
const topics = chapters.querySelector('#topics')
const links = [...topics.querySelectorAll('a')]
const groups = [...topics.querySelectorAll('section')]
const normalize = text => text.toLowerCase().normalize('NFD').replace(/\p{M}/gu, '')
const index = new Map(links.map(a => [a.href, normalize(a.textContent)]))
const root = new URL(links[0].href)
box.hidden = false

function filterTopics() {
  const terms = normalize(input.value.trim()).split(/\s+/)
  let count = 0
  for (const link of links) {
    link.hidden = !terms.every(term => index.get(link.href).includes(term))
    if (!link.hidden) count++
  }
  for (const group of groups) group.hidden = !group.querySelector('a:not([hidden])')
  status.textContent = input.value.trim() ? 'Resultados: ' + count : ''
  topics.scrollTop = 0
}

input.addEventListener('input', filterTopics)
input.addEventListener('focus', async () => {
  try {
    const response = await fetch(new URL('../api/search.json', root))
    if (!response.ok) return
    for (const page of await response.json()) {
      index.set(new URL(page.url, root).href, normalize(page.title + ' ' + page.text))
    }
    filterTopics()
  } catch {
    // The title filter still works offline.
  }
}, { once: true })
input.addEventListener('keydown', event => {
  if (event.key === 'Enter') topics.querySelector('a:not([hidden])')?.click()
  if (event.key === 'Escape') {
    input.value = ''
    filterTopics()
  }
})
document.addEventListener('keydown', event => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault()
    chapters.open = true
    input.focus()
  }
})
