// Navigation is filtered by the role's permissions for convenience only; the API enforces every check.
export const SECTIONS: { key: string; label: string; perm?: string }[] = [
  { key: "orders", label: "Đơn hàng", perm: "orders:read" },
  { key: "inventory", label: "Tồn kho", perm: "inventory:read" },
  { key: "listings", label: "Listing", perm: "listing:read" },
  { key: "inbox", label: "Hộp thư CSKH", perm: "cs:read" },
  { key: "drafts", label: "Bản nháp chờ duyệt", perm: "agent:run" },
  { key: "chat", label: "Trợ lý", perm: "agent:run" },
  { key: "suggestions", label: "Gợi ý", perm: "report:read" },
  { key: "reports", label: "Báo cáo", perm: "report:read" },
  { key: "kb", label: "Chính sách (KB)", perm: "cs:read" },
  { key: "connections", label: "Kết nối sàn", perm: "connection:manage" },
  { key: "sync", label: "Sức khỏe đồng bộ", perm: "connection:manage" },
  { key: "audit", label: "Nhật ký kiểm toán", perm: "audit:read" },
  { key: "settings", label: "Cài đặt" },
];
