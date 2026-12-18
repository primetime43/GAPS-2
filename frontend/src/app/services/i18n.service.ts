import { Injectable } from '@angular/core';
import { BehaviorSubject } from 'rxjs';
import { InterfaceLanguage, TRANSLATIONS } from '../i18n/translations';

@Injectable({ providedIn: 'root' })
export class I18nService {
  private readonly languageSubject = new BehaviorSubject<InterfaceLanguage>('en');

  readonly languageChanges = this.languageSubject.asObservable();

  get language(): InterfaceLanguage {
    return this.languageSubject.value;
  }

  use(language: string): void {
    const interfaceLanguage: InterfaceLanguage = language === 'fr' ? 'fr' : 'en';
    document.documentElement.lang = interfaceLanguage;
    this.languageSubject.next(interfaceLanguage);
  }

  translate(key: string, params?: Record<string, string | number>): string {
    let value = TRANSLATIONS[key]?.[this.language] || key;
    for (const [name, replacement] of Object.entries(params || {})) {
      value = value.replaceAll(`{{${name}}}`, String(replacement));
    }
    return value;
  }
}
