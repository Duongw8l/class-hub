// Tải tệp CSV dựng ngay trong trình duyệt (tệp mẫu, phiếu ghi điểm để in).

function csvCell(value: string): string {
  return /[",\n;]/.test(value) ? `"${value.replace(/"/g, '""')}"` : value
}

// CSV UTF-8 có BOM để Excel mở đúng tiếng Việt.
export function downloadCsv(fileName: string, headers: string[], rows: string[][]) {
  const text = [headers, ...rows].map((row) => row.map(csvCell).join(',')).join('\r\n')
  const blob = new Blob(['﻿', text], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = fileName
  link.click()
  URL.revokeObjectURL(url)
}

export function slugClass(name: string): string {
  return name.replace(/[^A-Za-z0-9]+/g, '')
}
