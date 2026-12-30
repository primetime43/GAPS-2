import { Component, OnDestroy, OnInit } from '@angular/core';
import { ActivatedRoute, Router } from '@angular/router';
import { Subject } from 'rxjs';
import { takeUntil } from 'rxjs/operators';
import {
  ScanHistoryEntry,
  ScanHistoryService,
} from '../../services/scan-history.service';
import { I18nService } from '../../services/i18n.service';

type MediaTypeFilter = 'all' | 'movie' | 'tv';
type ExportFormat = 'csv' | 'xlsx';

@Component({
  selector: 'app-scan-history',
  templateUrl: './scan-history.component.html',
  styleUrls: ['./scan-history.component.scss'],
  standalone: false,
})
export class ScanHistoryComponent implements OnInit, OnDestroy {
  loading = false;
  error = '';
  entries: ScanHistoryEntry[] = [];
  page = 1;
  total = 0;
  private snapshotId?: string;
  readonly pageSize = 10;
  mediaTypeFilter: MediaTypeFilter = 'all';

  // Per-row export state, keyed by entry.id.
  exportingFor: Record<string, ExportFormat | null> = {};
  rowError: Record<string, string> = {};

  private destroy$ = new Subject<void>();
  private loadChanged$ = new Subject<void>();

  constructor(
    private scanHistoryService: ScanHistoryService,
    private i18n: I18nService,
    private route: ActivatedRoute,
    private router: Router,
  ) {}

  ngOnInit(): void {
    this.route.queryParamMap
      .pipe(takeUntil(this.destroy$))
      .subscribe((params) => {
        const type = params.get('type');
        this.mediaTypeFilter =
          type === 'movie' || type === 'tv' ? type : 'all';
        this.load();
      });
  }

  ngOnDestroy(): void {
    this.destroy$.next();
    this.destroy$.complete();
  }

  refreshing = false;

  load(page?: number): void {
    this.loadChanged$.next();
    if (page === undefined) this.snapshotId = undefined;
    this.loading = !this.snapshotId;
    this.refreshing = !this.loading;
    this.error = '';
    const filter =
      this.mediaTypeFilter === 'all' ? undefined : this.mediaTypeFilter;
    this.scanHistoryService.page(filter, page ?? 1, this.pageSize, this.snapshotId).pipe(
      takeUntil(this.loadChanged$), takeUntil(this.destroy$),
    ).subscribe({
      next: (resp) => {
        this.entries = resp.history || [];
        this.page = resp.page;
        this.total = resp.total;
        this.snapshotId = resp.snapshotId;
        this.refreshing = false;
        this.loading = false;
      },
      error: (err) => {
        this.total = 0;
        this.entries = [];
        this.error = err?.error?.error || 'Failed to load scan history.';
        this.refreshing = false;
        this.loading = false;
      },
    });
  }

  setFilter(filter: MediaTypeFilter): void {
    if (this.mediaTypeFilter === filter) return;
    this.router.navigate([], {
      relativeTo: this.route,
      queryParams: filter === 'all' ? { type: null } : { type: filter },
      queryParamsHandling: 'merge',
    });
  }

  canExport(entry: ScanHistoryEntry): boolean {
    return !!entry.id && !!entry.hasGaps && entry.status === 'success';
  }

  /** Whether a row can be opened in the Missing view (needs stored gaps). */
  canOpen(entry: ScanHistoryEntry): boolean {
    return this.canExport(entry) || (!!entry.id && entry.status === 'partial');
  }

  /** Reopen this scan's gaps in the Missing view, like a manual scan. */
  openScan(entry: ScanHistoryEntry): void {
    if (!entry.id || !this.canOpen(entry)) return;
    this.router.navigate(['/recommended'], {
      queryParams: { scan: entry.id, type: entry.mediaType },
    });
  }

  exportTooltip(entry: ScanHistoryEntry, format: ExportFormat): string {
    if (!entry.id || !entry.hasGaps) {
      return 'No gap details stored for this scan — re-run the scan to enable export.';
    }
    return `Export this scan's gap list as ${format.toUpperCase()}`;
  }

  exportRow(entry: ScanHistoryEntry, format: ExportFormat): void {
    if (!entry.id || !this.canExport(entry) || this.exportingFor[entry.id]) return;
    const id = entry.id;
    this.exportingFor[id] = format;
    delete this.rowError[id];

    this.scanHistoryService.download(id, format, this.i18n.language).pipe(takeUntil(this.destroy$)).subscribe({
      next: (file) => {
        try {
          this.saveFile(entry, format, file);
        } catch {
          this.rowError[id] = 'Failed to build the export file.';
        } finally {
          this.exportingFor[id] = null;
        }
      },
      error: (err) => {
        this.exportingFor[id] = null;
        // Blob requests also receive error bodies as blobs.
        const messages: Record<number, string> = {
          404: 'Scan history entry not found',
          409: 'No gap details stored for this scan.',
        };
        this.rowError[id] = err?.error?.error || messages[err?.status] || 'Failed to load gaps.';
      },
    });
  }

  isExporting(entry: ScanHistoryEntry, format: ExportFormat): boolean {
    return !!entry.id && this.exportingFor[entry.id] === format;
  }

  private saveFile(entry: ScanHistoryEntry, format: ExportFormat, file: Blob): void {
    const date = (entry.timestamp || '').replace(/[:.]/g, '-').slice(0, 19);
    const prefix = entry.mediaType === 'tv' ? 'tv-scan' : 'movie-scan';
    const link = document.createElement('a');
    link.download = `${prefix}-${date || 'export'}.${format}`;
    link.href = URL.createObjectURL(file);
    try {
      link.click();
    } finally {
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    }
  }
}
