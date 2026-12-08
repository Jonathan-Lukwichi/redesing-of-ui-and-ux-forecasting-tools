/* A nurse is shown by staff_id only (Jonathan, 2026-12-08): no personal names
   anywhere in the app. A staff list may still carry a name column; the backend
   never sends it on, and this component never shows it. */

export default function NurseName({ id }) {
  return <span className="nurse-name">{id || ''}</span>;
}
