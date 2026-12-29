import { useQuery } from '@tanstack/react-query'
import { useEffect, useMemo, useRef, useState } from 'react'
import type { PointerEvent as ReactPointerEvent } from 'react'
import { fetchSubjectScores } from '../../api/analytics'
import { fetchClassStudents } from '../../api/imports'
import type { CropBox, ImagePreviewRequest } from '../../api/imports'
import { Icon } from '../Icon'
import { downloadCsv, slugClass } from './csv'
import { FilePicker } from './FilePicker'

interface ImageImportProps {
  classId: number
  className: string
  subjectId: number
  subjectName: string | null
  semester: number
  allowPartial: boolean
  busy: boolean
  onSubmit: (request: ImagePreviewRequest) => void
}

interface ColumnOption {
  name: string
  label: string
}

// Vùng khoanh nhỏ hơn thế (theo tỉ lệ ảnh) gần như chắc chắn là bấm nhầm.
const MIN_FRACTION = 0.03

function clamp(value: number): number {
  return Math.min(1, Math.max(0, value))
}

function columnOptions(txCount: number): ColumnOption[] {
  return [
    { name: 'stt', label: 'STT' },
    ...Array.from({ length: txCount }, (_, i) => ({ name: `tx${i + 1}`, label: `TX${i + 1}` })),
    { name: 'midterm', label: 'Giữa kỳ (GK)' },
    { name: 'final', label: 'Cuối kỳ (CK)' },
  ]
}

// Nhập điểm từ ảnh chụp sổ điểm: chọn ảnh, khoanh vùng chỉ gồm cột STT và cột điểm, chọn các cột có
// trong vùng, rồi gửi cho AI đọc. Kết quả là bản xem trước như nhập tệp; chưa ghi gì.
export function ImageImport({
  classId,
  className,
  subjectId,
  subjectName,
  semester,
  allowPartial,
  busy,
  onSubmit,
}: ImageImportProps) {
  const [image, setImage] = useState<File | null>(null)
  const [url, setUrl] = useState<string | null>(null)
  const [crop, setCrop] = useState<CropBox | null>(null)
  const [unchecked, setUnchecked] = useState<Set<string>>(new Set())
  const [firstStt, setFirstStt] = useState(1)
  const [printError, setPrintError] = useState(false)
  const frame = useRef<HTMLDivElement>(null)
  const dragStart = useRef<{ x: number; y: number } | null>(null)

  const scores = useQuery({
    queryKey: ['subject-scores', classId, subjectId, semester],
    queryFn: ({ signal }) =>
      fetchSubjectScores(classId, subjectId, semester === 2 ? 2 : 1, signal),
  })
  const txCount = scores.data?.subject.regular_required ?? 0
  const isComment = scores.data?.subject.assessment_type === 'comment'
  const options = useMemo(() => columnOptions(txCount), [txCount])
  const columns = options.map((o) => o.name).filter((name) => !unchecked.has(name))
  const hasStt = columns.includes('stt')
  const scoreColumnCount = columns.filter((name) => name !== 'stt').length

  // Địa chỉ tạm của ảnh để hiển thị; giải phóng khi đổi ảnh hoặc rời trang.
  const urlRef = useRef<string | null>(null)
  useEffect(
    () => () => {
      if (urlRef.current) URL.revokeObjectURL(urlRef.current)
    },
    [],
  )

  function pickImage(picked: File) {
    if (urlRef.current) URL.revokeObjectURL(urlRef.current)
    urlRef.current = URL.createObjectURL(picked)
    setImage(picked)
    setUrl(urlRef.current)
    setCrop(null)
  }

  function point(event: ReactPointerEvent<HTMLDivElement>) {
    const rect = frame.current?.getBoundingClientRect()
    if (!rect || rect.width === 0 || rect.height === 0) return null
    return {
      x: clamp((event.clientX - rect.left) / rect.width),
      y: clamp((event.clientY - rect.top) / rect.height),
    }
  }

  function onPointerDown(event: ReactPointerEvent<HTMLDivElement>) {
    if (busy) return
    const start = point(event)
    if (!start) return
    event.currentTarget.setPointerCapture(event.pointerId)
    dragStart.current = start
    setCrop({ x: start.x, y: start.y, w: 0, h: 0 })
  }

  function onPointerMove(event: ReactPointerEvent<HTMLDivElement>) {
    const start = dragStart.current
    const current = point(event)
    if (!start || !current) return
    setCrop({
      x: Math.min(start.x, current.x),
      y: Math.min(start.y, current.y),
      w: Math.abs(current.x - start.x),
      h: Math.abs(current.y - start.y),
    })
  }

  function onPointerUp() {
    dragStart.current = null
    setCrop((current) =>
      current && current.w >= MIN_FRACTION && current.h >= MIN_FRACTION ? current : null,
    )
  }

  function toggle(name: string) {
    setUnchecked((current) => {
      const next = new Set(current)
      if (next.has(name)) next.delete(name)
      else next.add(name)
      return next
    })
  }

  async function downloadSheet() {
    setPrintError(false)
    try {
      const students = await fetchClassStudents(classId)
      // Cùng thứ tự với máy chủ khi ghép STT với học sinh: theo mã HS.
      const sorted = [...students].sort((a, b) => {
        const left = a.student_code.toUpperCase()
        const right = b.student_code.toUpperCase()
        return left < right ? -1 : left > right ? 1 : 0
      })
      // Cột STT đặt sát các cột điểm để khoanh một vùng liền mà không lấy cột họ tên.
      const scoreHeaders = options.slice(1).map((o) => o.label)
      downloadCsv(
        `phieu-ghi-diem-${slugClass(className)}-mon${subjectId}-hk${semester}.csv`,
        ['Họ và tên', 'Mã HS', 'STT', ...scoreHeaders],
        sorted.map((s, i) => [
          s.full_name,
          s.student_code,
          String(i + 1),
          ...scoreHeaders.map(() => ''),
        ]),
      )
    } catch {
      setPrintError(true)
    }
  }

  const ready = image !== null && crop !== null && scoreColumnCount > 0 && !isComment && !busy

  if (scores.isError) {
    return (
      <p role="alert" className="text-sm text-red-700">
        Không tải được thông tin môn học. Hãy tải lại trang.
      </p>
    )
  }

  if (isComment) {
    return (
      <p className="rounded-xl bg-amber-50 p-3 text-sm text-amber-900 ring-1 ring-amber-200">
        Nhập từ ảnh hiện chỉ dùng cho môn tính điểm. Môn {subjectName ?? 'này'} đánh giá bằng nhận
        xét, hãy nhập bằng tệp Excel hoặc sửa tay.
      </p>
    )
  }

  return (
    <div className="space-y-4">
      <div className="space-y-2 rounded-xl bg-tint p-4 text-sm text-slate-700">
        <p>
          <strong>Cách dùng:</strong> chụp trang sổ điểm (thẳng, đủ sáng), chọn ảnh, rồi{' '}
          <strong>kéo chuột khoanh vùng chỉ gồm các cột điểm (và cột STT nếu nằm liền)</strong>. AI đọc chữ số
          trong vùng khoanh; bạn xem trước từng điểm và chỉ khi bấm "Xác nhận nhập" điểm mới được
          ghi.
        </p>
        <p>
          <strong>Bảo vệ dữ liệu học sinh:</strong> đừng khoanh cột họ tên. Máy chủ chỉ gửi phần ảnh
          trong vùng khoanh cho AI, bỏ mọi thông tin kèm ảnh, và không lưu ảnh.
        </p>
        <p>
          STT được ghép với học sinh theo thứ tự danh sách lớp trong hệ thống (theo mã HS). Phiếu ghi
          điểm dưới đây đặt cột STT sát các cột điểm để khoanh một vùng liền. Sổ in sẵn có cột họ
          tên nằm giữa STT và cột điểm thì khoanh chỉ các cột điểm và bỏ chọn ô STT bên dưới.
        </p>
        <button
          type="button"
          onClick={() => void downloadSheet()}
          disabled={scores.isPending}
          className="btn-secondary btn-sm"
        >
          <Icon name="file" className="h-4 w-4" />
          Tải phiếu ghi điểm có STT để in ({subjectName ?? 'môn'}, lớp {className}, .csv)
        </button>
        {printError && (
          <p role="alert" className="text-red-700">
            Không tạo được phiếu. Hãy thử lại.
          </p>
        )}
      </div>

      <FilePicker
        file={image}
        onPick={pickImage}
        disabled={busy}
        accept="image/jpeg,image/png,image/webp"
        hint="Ảnh JPEG, PNG hoặc WEBP, tối đa 10 MB"
      />

      {url && (
        <div className="space-y-2">
          <p id="huong-dan-khoanh" className="text-sm text-slate-600">
            Kéo chuột (hoặc kéo ngón tay) trên ảnh để khoanh vùng. Khoanh lại để thay vùng cũ.
          </p>
          <div
            ref={frame}
            role="application"
            aria-label="Ảnh sổ điểm, kéo để khoanh vùng cột STT và cột điểm"
            aria-describedby="huong-dan-khoanh"
            onPointerDown={onPointerDown}
            onPointerMove={onPointerMove}
            onPointerUp={onPointerUp}
            onPointerCancel={onPointerUp}
            className="relative inline-block max-w-full touch-none select-none overflow-hidden rounded-xl ring-1 ring-slate-300"
            style={{ cursor: busy ? 'not-allowed' : 'crosshair' }}
          >
            <img
              src={url}
              alt="Ảnh sổ điểm đã chọn"
              draggable={false}
              className="block max-h-[70vh] max-w-full"
            />
            {crop && (
              <div
                aria-hidden="true"
                className="pointer-events-none absolute border-2 border-brand-600 bg-brand-500/15"
                style={{
                  left: `${crop.x * 100}%`,
                  top: `${crop.y * 100}%`,
                  width: `${crop.w * 100}%`,
                  height: `${crop.h * 100}%`,
                  boxShadow: '0 0 0 9999px rgba(15, 23, 42, 0.45)',
                }}
              />
            )}
          </div>
          <p aria-live="polite" className="text-sm text-slate-600">
            {crop
              ? `Đã khoanh vùng rộng ${Math.round(crop.w * 100)}% và cao ${Math.round(crop.h * 100)}% ảnh.`
              : 'Chưa khoanh vùng nào.'}
          </p>
        </div>
      )}

      <fieldset className="space-y-2">
        <legend className="text-sm font-medium text-slate-700">
          Các cột có trong vùng khoanh, từ trái sang phải (bỏ chọn cột không có trong ảnh)
        </legend>
        <div className="flex flex-wrap gap-2">
          {options.map((option) => (
            <label
              key={option.name}
              className="flex items-center gap-2 rounded-lg border border-slate-300 px-3 py-1.5 text-sm"
            >
              <input
                type="checkbox"
                checked={!unchecked.has(option.name)}
                disabled={busy}
                onChange={() => toggle(option.name)}
              />
              {option.label}
            </label>
          ))}
        </div>
        {!hasStt && (
          <label className="flex flex-wrap items-center gap-2 text-sm text-slate-700">
            Vùng khoanh không có cột STT: dòng đầu tiên trong vùng là STT
            <input
              type="number"
              min={1}
              max={200}
              value={firstStt}
              disabled={busy}
              onChange={(event) => setFirstStt(Math.max(1, Number(event.target.value) || 1))}
              className="input w-20"
            />
            <span className="text-slate-500">
              (AI đánh số các dòng tiếp theo từ trên xuống; hãy so kỹ bản xem trước.)
            </span>
          </label>
        )}
      </fieldset>

      <div className="flex flex-wrap items-center gap-3">
        <button
          type="button"
          disabled={!ready}
          onClick={() =>
            image &&
            crop &&
            onSubmit({
              classId,
              subjectId,
              semester,
              image,
              crop,
              columns,
              firstStt,
              allowPartial,
            })
          }
          className="btn-primary"
        >
          <Icon name="upload" className="h-4 w-4" />
          {busy ? 'AI đang đọc ảnh…' : 'Gửi AI đọc vùng đã khoanh'}
        </button>
        {crop && !busy && (
          <button type="button" onClick={() => setCrop(null)} className="btn-secondary btn-sm">
            Xoá vùng khoanh
          </button>
        )}
      </div>
    </div>
  )
}
