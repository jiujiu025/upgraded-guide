import {
  Activity, Bell, Box, CircleDollarSign, Database, Globe, MessageSquare, PackageSearch, ReceiptText, Server, Tags,
  ScrollText, ShieldCheck, Terminal, Timer, UserCog, Users,
} from 'lucide-vue-next'

export function getAdminNavigation(role) {
  return [
    ['订单处理', '/admin', Box],
    ['订单中心', '/admin/orders', PackageSearch],
    ['财务中心', '/admin/finance', CircleDollarSign],
    ['客户管理', '/admin/customers', Users],
    ['商品与价格', '/admin/catalog', Tags],
    ['线路健康', '/admin/health', Activity],
    ['定时任务', '/admin/tasks', Timer],
    ['操作审计', '/admin/audit', ScrollText],
    ['系统日志', '/admin/logs', Terminal],
    ['通知渠道', '/admin/notifications', Bell],
    ['全量会话', '/admin/inbox', MessageSquare],
    ['IP 资源池', '/admin/ip-pool', Globe],
    ['上游资源池', '/admin/resource-pool', Database],
    ['中转面板', '/admin/transit-panels', Server],
    ['采购记录', '/admin/procurements', ReceiptText],
    ['安全中心', '/admin/security', ShieldCheck],
    ...(role === 'super_admin' ? [['销售管理', '/admin/sales-management', UserCog]] : []),
  ]
}
