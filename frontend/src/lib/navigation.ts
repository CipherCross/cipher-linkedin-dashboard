import {
  Activity,
  BookOpen,
  Building2,
  CalendarCheck2,
  ClipboardCheck,
  GraduationCap,
  FileSpreadsheet,
  FlaskConical,
  Inbox,
  KanbanSquare,
  LayoutDashboard,
  Search,
  Sparkles,
  Target,
  UserCog,
  Users,
  Workflow,
} from 'lucide-react'
import type { LucideIcon } from 'lucide-react'
import { instanceName } from './leads'
import type { CampaignMetrics, Instance } from './types'

export type SkeletonVariant = 'overview' | 'table' | 'list' | 'simple'
/** `legacy` is not a rail section — it is where a route lives once it is no
 *  longer part of anybody's workflow but still has to resolve. */
export type NavigationSectionId = 'primary' | 'strategy' | 'administration' | 'legacy'
export type NavigationPlacement = 'main' | 'footer'

export const APP_ROUTE_SEGMENTS = {
  campaign: 'campaign/:id',
  accountsRedirect: 'accounts',
  account: 'account/:id',
  leads: 'leads',
  companies: 'companies',
  company: 'companies/:base/:recordId',
  pipeline: 'pipeline',
  followUps: 'follow-ups',
  replies: 'replies',
  inbox: 'inbox',
  sentimentAnalysis: 'sentiment-analysis',
  review: 'review',
  csvImport: 'csv-import',
  playbook: 'playbook',
  coachTraining: 'coach-training',
  searches: 'searches',
  icp: 'icp',
  hypotheses: 'hypotheses',
  sequences: 'sequences',
  sequence: 'sequences/:id',
  health: 'health',
  team: 'team',
  chat: 'chat',
  neonActivity: 'neon-activity',
} as const

function routeTo(segment: string): string {
  return `/${segment}`
}

export interface NavigationItem {
  id: string
  to: string
  label: string
  icon: LucideIcon
  section: NavigationSectionId
  end?: boolean
  adminOnly?: boolean
  skeleton: SkeletonVariant
  keywords?: string[]
}

export interface NavigationSection {
  id: NavigationSectionId
  label: string | null
  collapsible: boolean
  placement: NavigationPlacement
  items: NavigationItem[]
}

const ITEMS: Record<string, Omit<NavigationItem, 'section'>> = {
  overview: {
    id: 'overview',
    to: '/',
    label: 'Overview',
    icon: LayoutDashboard,
    end: true,
    skeleton: 'overview',
    keywords: ['home', 'dashboard'],
  },
  followUps: {
    id: 'follow-ups',
    to: routeTo(APP_ROUTE_SEGMENTS.followUps),
    label: 'Follow-ups',
    icon: CalendarCheck2,
    skeleton: 'table',
    keywords: ['tasks', 'next actions'],
  },
  replies: {
    id: 'replies',
    to: routeTo(APP_ROUTE_SEGMENTS.replies),
    label: 'Replies',
    icon: ClipboardCheck,
    skeleton: 'table',
    keywords: ['inbox', 'responses', 'manual review'],
  },
  inbox: {
    id: 'inbox',
    to: routeTo(APP_ROUTE_SEGMENTS.inbox),
    label: 'Inbox',
    icon: Inbox,
    skeleton: 'table',
    keywords: ['messages', 'chat', 'conversations', 'write', 'send', 'schedule', 'linkedin'],
  },
  pipeline: {
    id: 'pipeline',
    to: routeTo(APP_ROUTE_SEGMENTS.pipeline),
    label: 'Pipeline',
    icon: KanbanSquare,
    skeleton: 'table',
    keywords: ['crm', 'deals'],
  },
  leads: {
    id: 'leads',
    to: routeTo(APP_ROUTE_SEGMENTS.leads),
    label: 'Leads',
    icon: Users,
    skeleton: 'table',
    keywords: ['people', 'replies'],
  },
  companies: {
    id: 'companies',
    to: routeTo(APP_ROUTE_SEGMENTS.companies),
    label: 'Companies',
    icon: Building2,
    skeleton: 'table',
    keywords: ['airtable', 'accounts', 'countries', 'geography', 'hq'],
  },
  chat: {
    id: 'chat',
    to: routeTo(APP_ROUTE_SEGMENTS.chat),
    label: 'Chat',
    icon: Sparkles,
    skeleton: 'simple',
    keywords: ['assistant', 'ai'],
  },
  review: {
    id: 'review',
    to: routeTo(APP_ROUTE_SEGMENTS.review),
    label: 'Review',
    icon: ClipboardCheck,
    skeleton: 'table',
    keywords: ['results', 'analysis'],
  },
  sentimentAnalysis: {
    id: 'sentiment-analysis',
    to: routeTo(APP_ROUTE_SEGMENTS.sentimentAnalysis),
    label: 'Sentiment Analysis',
    icon: Activity,
    skeleton: 'overview',
    keywords: ['replies', 'sentiment', 'reasons', 'analytics'],
  },
  playbook: {
    id: 'playbook',
    to: routeTo(APP_ROUTE_SEGMENTS.playbook),
    label: 'Playbook',
    icon: BookOpen,
    skeleton: 'simple',
    keywords: ['guidance', 'process'],
  },
  coachTraining: {
    id: 'coach-training',
    to: routeTo(APP_ROUTE_SEGMENTS.coachTraining),
    label: 'Coach training',
    icon: GraduationCap,
    skeleton: 'simple',
    keywords: ['ai coach', 'prompt', 'train', 'ideas'],
  },
  searches: {
    id: 'searches',
    to: routeTo(APP_ROUTE_SEGMENTS.searches),
    label: 'Searches',
    icon: Search,
    skeleton: 'simple',
    keywords: ['saved searches', 'sourcing'],
  },
  icps: {
    id: 'icps',
    to: routeTo(APP_ROUTE_SEGMENTS.icp),
    label: 'ICPs',
    icon: Target,
    skeleton: 'simple',
    keywords: ['ideal customer profiles', 'audiences'],
  },
  hypotheses: {
    id: 'hypotheses',
    to: routeTo(APP_ROUTE_SEGMENTS.hypotheses),
    label: 'Hypotheses',
    icon: FlaskConical,
    skeleton: 'simple',
    keywords: ['experiments', 'ideas'],
  },
  sequences: {
    id: 'sequences',
    to: routeTo(APP_ROUTE_SEGMENTS.sequences),
    /* One user-facing name for this route. The sidebar said "Sequence Builder"
     * and the landing page said "Sequence Hub"; the sections inside it are
     * still Deployments and Build. Both old names stay searchable. */
    label: 'Sequences',
    icon: Workflow,
    skeleton: 'simple',
    keywords: ['sequence hub', 'sequence builder', 'messages', 'copy', 'linkedin', 'ab test', 'variations', 'deployments'],
  },
  team: {
    id: 'team',
    to: routeTo(APP_ROUTE_SEGMENTS.team),
    label: 'Team',
    icon: UserCog,
    skeleton: 'overview',
    keywords: ['members', 'users'],
  },
  csvImport: {
    id: 'csv-import',
    to: routeTo(APP_ROUTE_SEGMENTS.csvImport),
    label: 'CSV Import',
    icon: FileSpreadsheet,
    adminOnly: true,
    skeleton: 'table',
    keywords: ['apollo', 'airtable', 'upload'],
  },
  health: {
    id: 'health',
    to: routeTo(APP_ROUTE_SEGMENTS.health),
    label: 'Health',
    icon: Activity,
    skeleton: 'table',
    keywords: ['sync', 'status', 'agents'],
  },
}

function inSection(
  section: NavigationSectionId,
  item: Omit<NavigationItem, 'section'>,
): NavigationItem {
  return { ...item, section }
}

export const NAVIGATION_SECTIONS: NavigationSection[] = [
  {
    id: 'primary',
    label: null,
    collapsible: false,
    placement: 'main',
    items: [
      inSection('primary', ITEMS.overview),
      inSection('primary', ITEMS.sequences),
      inSection('primary', ITEMS.followUps),
      inSection('primary', ITEMS.inbox),
      inSection('primary', ITEMS.replies),
      inSection('primary', ITEMS.pipeline),
      inSection('primary', ITEMS.leads),
      inSection('primary', ITEMS.companies),
      inSection('primary', ITEMS.chat),
    ],
  },
  {
    id: 'strategy',
    label: 'Strategy',
    collapsible: true,
    placement: 'main',
    items: [
      inSection('strategy', ITEMS.review),
      inSection('strategy', ITEMS.sentimentAnalysis),
      inSection('strategy', ITEMS.playbook),
      inSection('strategy', ITEMS.coachTraining),
      inSection('strategy', ITEMS.searches),
    ],
  },
  {
    id: 'administration',
    label: 'Administration',
    collapsible: true,
    placement: 'footer',
    items: [
      inSection('administration', ITEMS.team),
      // Admin-only. Moved here from the primary list when Companies joined it,
      // so the rail still fits 1280×720 with Strategy open.
      inSection('administration', ITEMS.csvImport),
      inSection('administration', ITEMS.health),
    ],
  },
]

export const NAVIGATION_ITEMS = NAVIGATION_SECTIONS.flatMap((section) => section.items)

/**
 * Routes that still work but no longer appear anywhere a person can click.
 *
 * ICPs and Hypotheses were retired from the rail when sequences became the
 * operating object, but their rows, their `/api` contracts and the briefing and
 * coaching prompts that read them are all untouched — so the routes have to
 * keep resolving, keep their page title and keep their loading shape. They are
 * deliberately outside `NAVIGATION_ITEMS`, which is what the rail and the
 * ⌘K palette render: hidden means unlisted, not unreachable.
 */
export const LEGACY_NAVIGATION_ITEMS: NavigationItem[] = [
  inSection('legacy', ITEMS.icps),
  inSection('legacy', ITEMS.hypotheses),
]

/** Every item that owns a route, visible or not. */
export const ROUTED_NAVIGATION_ITEMS = [...NAVIGATION_ITEMS, ...LEGACY_NAVIGATION_ITEMS]

export function navigationItemMatches(pathname: string, item: NavigationItem): boolean {
  return item.end
    ? pathname === item.to
    : pathname === item.to || pathname.startsWith(`${item.to}/`)
}

export function navigationItemForPath(pathname: string): NavigationItem | null {
  return ROUTED_NAVIGATION_ITEMS.find((item) => navigationItemMatches(pathname, item)) ?? null
}

export function pageNameForPath(pathname: string): string | null {
  return navigationItemForPath(pathname)?.label ?? null
}

export function skeletonVariantForPath(pathname: string): SkeletonVariant {
  return navigationItemForPath(pathname)?.skeleton ?? 'overview'
}

export function visibleNavigationItems(isAdmin: boolean): NavigationItem[] {
  return NAVIGATION_ITEMS.filter((item) => !item.adminOnly || isAdmin)
}

export type QuickNavigationKind = 'page' | 'account' | 'campaign'

export interface QuickNavigationDestination {
  id: string
  to: string
  label: string
  meta: string
  kind: QuickNavigationKind
  searchText: string
  icon?: LucideIcon
}

export interface QuickNavigationSource {
  instances: Instance[]
  campaigns: CampaignMetrics[]
}

function normalized(value: string): string {
  return value
    .normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .trim()
}

export function buildQuickNavigationDestinations(
  source: QuickNavigationSource | null,
  isAdmin: boolean,
): QuickNavigationDestination[] {
  const pages = visibleNavigationItems(isAdmin).map((item) => {
    const section = NAVIGATION_SECTIONS.find((candidate) => candidate.id === item.section)
    const meta = section?.label ?? 'Main'
    return {
      id: `page:${item.id}`,
      to: item.to,
      label: item.label,
      meta,
      kind: 'page' as const,
      searchText: normalized([item.label, meta, ...(item.keywords ?? [])].join(' ')),
      icon: item.icon,
    }
  })

  if (!source) return pages

  const names = new Map(source.instances.map((instance) => [
    instance.id,
    instanceName(instance),
  ]))
  const accounts: QuickNavigationDestination[] = source.instances.map((instance) => {
    const label = instanceName(instance)
    return {
      id: `account:${instance.id}`,
      to: `/${APP_ROUTE_SEGMENTS.account.replace(':id', encodeURIComponent(instance.id))}`,
      label,
      meta: 'Account',
      kind: 'account',
      searchText: normalized(`${label} ${instance.id} account`),
    }
  })
  const campaigns: QuickNavigationDestination[] = source.campaigns.map((campaign) => {
    const account = names.get(campaign.instance_id) ?? campaign.instance_id
    return {
      id: `campaign:${campaign.campaign_id}`,
      to: `/${APP_ROUTE_SEGMENTS.campaign.replace(':id', encodeURIComponent(campaign.campaign_id))}`,
      label: campaign.campaign_name,
      meta: `Campaign · ${account}`,
      kind: 'campaign',
      searchText: normalized(
        `${campaign.campaign_name} ${campaign.campaign_id} ${account} campaign`,
      ),
    }
  })

  return [...pages, ...accounts, ...campaigns]
}

export function filterQuickNavigationDestinations(
  destinations: QuickNavigationDestination[],
  query: string,
  limit = 16,
): QuickNavigationDestination[] {
  const q = normalized(query)
  if (!q) return destinations.filter((item) => item.kind === 'page').slice(0, limit)

  const tokens = q.split(/\s+/).filter(Boolean)
  return destinations
    .filter((item) => tokens.every((token) => item.searchText.includes(token)))
    .sort((a, b) => {
      const aLabel = normalized(a.label)
      const bLabel = normalized(b.label)
      const aExact = aLabel === q ? 0 : aLabel.startsWith(q) ? 1 : 2
      const bExact = bLabel === q ? 0 : bLabel.startsWith(q) ? 1 : 2
      if (aExact !== bExact) return aExact - bExact
      if (a.kind !== b.kind) return a.kind === 'page' ? -1 : b.kind === 'page' ? 1 : 0
      return a.label.localeCompare(b.label)
    })
    .slice(0, limit)
}
