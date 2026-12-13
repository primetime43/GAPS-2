import { CommonModule } from '@angular/common';
import { Component, DestroyRef, OnInit, inject } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { exhaustMap, takeWhile, timer } from 'rxjs';
import { ActiveServer, ActiveServerService } from '../../services/active-server.service';
import {
  CompletenessStatus, EpisodeExclusion, IncompleteShow, TvCompletenessService,
} from '../../services/tv-completeness.service';

@Component({
  selector: 'app-tv-completeness',
  standalone: true,
  imports: [CommonModule, FormsModule, RouterLink],
  templateUrl: './tv-completeness.component.html',
})
export class TvCompletenessComponent implements OnInit {
  private readonly destroyRef = inject(DestroyRef);
  server: ActiveServer | null = null;
  libraries: string[] = [];
  selected = new Set<string>();
  status: CompletenessStatus | null = null;
  loading = true;
  scanning = false;
  saving = false;
  error = '';
  library = '';
  query = '';

  constructor(private activeServer: ActiveServerService, private completeness: TvCompletenessService) {}

  ngOnInit(): void {
    this.activeServer.getActive().pipe(takeUntilDestroyed(this.destroyRef)).subscribe(server => {
      this.server = server;
      this.libraries = [...new Set(server?.libraries.filter(lib => lib.type === 'show' || lib.type === 'tvshows')
        .map(lib => lib.title))];
      this.selected = new Set(this.libraries);
      if (server) this.watchStatus(server);
      else this.loading = false;
    });
  }

  get visibleShows(): IncompleteShow[] {
    const query = this.query.trim().toLowerCase();
    return (this.status?.result?.shows ?? []).filter(show =>
      (!this.library || show.library === this.library) && show.name.toLowerCase().includes(query));
  }

  toggleLibrary(library: string, checked: boolean): void {
    if (checked) this.selected.add(library);
    else this.selected.delete(library);
  }

  scan(): void {
    if (!this.server || this.scanning || this.saving || !this.selected.size) return;
    const server = this.server;
    this.error = '';
    this.scanning = true;
    this.completeness.scan(server.source, [...this.selected]).pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: () => this.watchStatus(server),
      error: error => this.reportError(error),
    });
  }

  refresh(): void {
    if (!this.server || this.loading || this.scanning || this.saving) return;
    this.error = '';
    this.loading = true;
    this.watchStatus(this.server);
  }

  exclude(show: IncompleteShow, season: number | null = null, episode: number | null = null): void {
    this.saveExclusion({ tmdbId: show.tmdbId, name: show.name, season, episode }, true);
  }

  saveExclusion(exclusion: EpisodeExclusion, exclude: boolean): void {
    if (!this.server || this.saving || this.scanning) return;
    this.saving = true;
    this.error = '';
    this.completeness.setExclusion(this.server.source, exclusion, exclude)
      .pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
        next: status => {
          this.applyStatus(status);
          if (status.scanning && this.server) this.watchStatus(this.server);
        },
        error: error => this.reportError(error),
      });
  }

  private watchStatus(server: ActiveServer): void {
    timer(0, 2000).pipe(
      exhaustMap(() => this.completeness.status(server.source)),
      takeWhile(status => status.scanning, true),
      takeUntilDestroyed(this.destroyRef),
    ).subscribe({
      next: status => {
        this.applyStatus(status);
        if (status.scanning) return;
        if (this.library && !status.result?.libraries.includes(this.library)) this.library = '';
      },
      error: error => this.reportError(error),
    });
  }

  private applyStatus(status: CompletenessStatus): void {
    this.status = status;
    this.scanning = status.scanning;
    this.loading = false;
    this.saving = false;
  }

  private reportError(error: { error?: { error?: string } }): void {
    this.error = error.error?.error || 'Could not reach the episode scan service. Try again.';
    this.scanning = false;
    this.loading = false;
    this.saving = false;
  }
}
