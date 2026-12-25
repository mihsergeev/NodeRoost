// Незаконченная правка на странице (список имен DNS): раздел меняется кнопкой в
// шапке, а страница о переходе не знает, и правка пропадала без вопроса.
let unsaved = false

function warn(e: BeforeUnloadEvent) {
  e.preventDefault()
}

export function setUnsaved(value: boolean) {
  if (value === unsaved) return
  unsaved = value
  if (value) window.addEventListener('beforeunload', warn)
  else window.removeEventListener('beforeunload', warn)
}

// Можно ли уйти со страницы: правки нет или ее согласны потерять.
export function mayLeave(question: string): boolean {
  return !unsaved || window.confirm(question)
}
