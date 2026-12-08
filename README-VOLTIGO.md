# Voltigo — tymczasowe wdrożenie Railway

Odrębna gałąź GitHub do tymczasowego uruchomienia. Nie modyfikuje głównej strony GitHub Pages.

## Zmienne środowiskowe (wyłącznie Railway, nie GitHub)
- ADMIN_PASSWORD (silne hasło administratora)
- FLASK_SECRET_KEY (losowy tajny klucz sesji)
- ALLEGRO_CLIENT_ID, ALLEGRO_CLIENT_SECRET (Allegro Developer Apps)
- HOMESCREEN_CSV_URL (prywatny link z hurtowni)
- DATA_DIR=/data
- PORT=8080

Zamontuj trwały Railway Volume jako /data. Aplikacja używa HTTPS przez Railway Proxy i bezpiecznych cookies. Publiczne API /health tylko informuje o kondycji serwera.

Dostępne: chroniony panel, Device Code Allegro, zapisywanie i odnawianie tokenu, kontrola stanu konta, bezpieczny podgląd HomeScreen.

Niedostępne: automatyczne wystawianie masowych ofert, obsługa zamówień, wysyłek i rozliczeń. Tych funkcji nie należy uznawać za działające bez pełnej implementacji.

## Migracja na OVH
Przenieś kod GitHub, zmienne środowiskowe z panelu Railway oraz kopię /data/allegro_tokens.json do katalogu danych OVH. Ustaw HTTPS i skonfiguruj wolumen Docker. Nie zapisuj sekretów ani tokenów w Git.
