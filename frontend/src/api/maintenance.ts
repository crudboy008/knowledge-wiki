import type { PageRevision } from './contracts'

export type {
  MaintenanceReceipt, PageChange, PageRevision, PageRevisionDetail, VersionChanges,
} from './contracts'

/** 列表操作只需当前版的页面身份、路径和修订。 */
export type ManagedPage = Pick<PageRevision, 'page_id' | 'title' | 'path' | 'revision_id' | 'deleted'>
