import {HttpClient, HttpErrorResponse} from '@angular/common/http';
import {ChangeDetectionStrategy, Component, DestroyRef, computed, inject, signal} from '@angular/core';
import {FormsModule} from '@angular/forms';
import {RouterLink} from '@angular/router';
import {TranslocoDirective, TranslocoService} from '@jsverse/transloco';
import {firstValueFrom, Subscription, timer} from 'rxjs';
import {exhaustMap, takeWhile} from 'rxjs/operators';
import {API_CONFIG} from '../../core/config/api-config';

type Mode = 'fill' | 'replace';
type Action = 'scan' | 'series' | 'books';
type LinkStatus = 'pending' | 'found' | 'missing' | 'review';

interface CatalogueBook {
  id: number;
  title: string;
  authors: string[];
  seriesName?: string;
  status: LinkStatus;
  bookUrl: string | null;
  seriesUrl: string | null;
  scannedAt: string | null;
}

interface Change {
  name: string;
  current: string | number | null;
  proposed: string | number;
}

interface Proposal {
  bookId: number;
  title: string;
  fields: Change[];
}

interface ModuleJob {
  id: string;
  kind: Action;
  mode: Mode;
  state: 'running' | 'preview' | 'done' | 'failed';
  total: number;
  done: number;
  updated: number;
  warnings: string[];
  proposals: Proposal[];
}

interface CatalogueState {
  books: CatalogueBook[];
  mode: Mode;
  job: ModuleJob | null;
}

@Component({
  selector: 'app-booknode',
  imports: [FormsModule, RouterLink, TranslocoDirective],
  templateUrl: './booknode.component.html',
  styleUrl: './booknode.component.scss',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class BooknodeComponent {
  private readonly http = inject(HttpClient);
  private readonly t = inject(TranslocoService);
  private readonly destroyRef = inject(DestroyRef);
  private readonly endpoint = `${API_CONFIG.BASE_URL}/api/v1/booknode-module`;
  private poll?: Subscription;

  protected readonly enabled = signal<boolean | null>(null);
  protected readonly busy = signal(false);
  protected readonly error = signal('');
  protected readonly books = signal<CatalogueBook[]>([]);
  protected readonly job = signal<ModuleJob | null>(null);
  protected readonly selected = signal<ReadonlySet<number>>(new Set());
  protected readonly selectedChanges = signal<Record<string, string[]>>({});
  protected readonly editing = signal<CatalogueBook | null>(null);
  protected readonly search = signal('');
  protected readonly status = signal<LinkStatus | 'all'>('all');
  protected readonly shown = signal(100);
  protected readonly increaseShown = (value: number) => value + 100;
  protected readonly pending = computed(() => this.books().filter(book => book.status === 'pending').length);
  protected readonly linked = computed(() => this.books().filter(book => book.status === 'found').length);
  protected readonly working = computed(() => this.busy() || this.job()?.state === 'running');
  protected readonly hasChanges = computed(() => Object.keys(this.selectedChanges()).length > 0);
  protected readonly statuses: LinkStatus[] = ['pending', 'found', 'missing', 'review'];
  protected mode: Mode = 'fill';
  protected remember = false;
  protected covers = true;
  protected bookUrl = '';
  protected seriesUrl = '';

  protected readonly filteredBooks = computed(() => {
    const query = this.search().trim().toLowerCase();
    const status = this.status();
    return this.books().filter(book => (status === 'all' || book.status === status)
      && (!query || [book.title, ...book.authors, book.seriesName].some(value => value?.toLowerCase().includes(query))));
  });

  constructor() {
    this.destroyRef.onDestroy(() => this.poll?.unsubscribe());
    void this.load();
  }

  protected async load(): Promise<void> {
    await this.perform(async () => {
      const {enabled} = await firstValueFrom(this.http.get<{enabled: boolean}>(`${this.endpoint}/enabled`));
      this.enabled.set(enabled);
      if (enabled) {
        await this.loadCatalogue();
        const job = this.job();
        if (job?.state === 'running') this.watch(job.id);
      }
    });
  }

  private async loadCatalogue(): Promise<void> {
    const state = await firstValueFrom(this.http.get<CatalogueState>(`${this.endpoint}/state`));
    this.books.set(state.books);
    this.mode = state.mode;
    this.showJob(state.job);
  }

  protected toggleBook(id: number, checked: boolean): void {
    const selected = new Set(this.selected());
    if (checked) selected.add(id);
    else selected.delete(id);
    this.selected.set(selected);
  }

  protected toggleChange(id: number, name: string, checked: boolean): void {
    const selected = {...this.selectedChanges()};
    const fields = (selected[id] ?? []).filter(field => field !== name);
    if (checked) fields.push(name);
    if (fields.length) selected[id] = fields;
    else delete selected[id];
    this.selectedChanges.set(selected);
  }

  protected async start(kind: Action, rescan = false): Promise<void> {
    await this.perform(async () => {
      const bookIds = kind === 'scan' && !rescan ? [] : [...this.selected()];
      const payload = {
        ...(bookIds.length ? {bookIds} : {}),
        mode: this.mode, remember: this.remember, covers: this.covers, rescan,
      };
      const job = await firstValueFrom(this.http.post<ModuleJob>(`${this.endpoint}/${kind}`, payload));
      this.showJob(job);
      this.watch(job.id);
    });
  }

  protected async apply(): Promise<void> {
    const preview = this.job();
    if (preview?.state !== 'preview' || !this.hasChanges()) return;
    await this.perform(async () => {
      const job = await firstValueFrom(this.http.post<ModuleJob>(`${this.endpoint}/jobs/${preview.id}/apply`, {
        selection: this.selectedChanges(),
      }));
      this.showJob(job);
      this.watch(job.id);
    });
  }

  private showJob(job: ModuleJob | null): void {
    const previous = this.job();
    this.job.set(job);
    if (job?.state === 'preview' && (previous?.id !== job.id || previous.state !== 'preview')) {
      this.selectedChanges.set(job.mode === 'fill'
        ? Object.fromEntries(job.proposals.map(proposal => [proposal.bookId, proposal.fields.map(field => field.name)]))
        : {});
    }
  }

  private watch(id: string): void {
    this.poll?.unsubscribe();
    this.poll = timer(0, 1000).pipe(
      exhaustMap(() => this.http.get<ModuleJob>(`${this.endpoint}/jobs/${id}`)),
      takeWhile(job => job.state === 'running', true),
    ).subscribe({
      next: job => {
        this.showJob(job);
        if (job.kind === 'scan' && job.state !== 'running') void this.perform(() => this.loadCatalogue());
      },
      error: error => this.showError(error),
    });
  }

  protected editLinks(book: CatalogueBook): void {
    this.bookUrl = book.bookUrl ?? '';
    this.seriesUrl = book.seriesUrl ?? '';
    this.editing.set(book);
  }

  protected async saveLinks(): Promise<void> {
    const book = this.editing();
    if (!book) return;
    await this.perform(async () => {
      await firstValueFrom(this.http.post(`${this.endpoint}/links`, {
        bookId: book.id, bookUrl: this.bookUrl.trim(), seriesUrl: this.seriesUrl.trim(),
      }));
      this.editing.set(null);
      await this.loadCatalogue();
    });
  }

  protected booknodeSearch(title: string): string {
    return `https://booknode.com/search?q=${encodeURIComponent(title)}`;
  }

  private async perform(task: () => Promise<void>): Promise<void> {
    if (this.busy()) return;
    this.busy.set(true);
    this.error.set('');
    try {
      await task();
    } catch (error) {
      this.showError(error);
    } finally {
      this.busy.set(false);
    }
  }

  private showError(error: unknown): void {
    const message = error instanceof HttpErrorResponse ? error.error?.error : null;
    this.error.set(typeof message === 'string' ? message : this.t.translate('booknode.requestError'));
  }
}
