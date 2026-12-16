LUANYI BLAST — BUILD BETA BAILEYS

KOMPONEN
- Aplikasi desktop Python/PySide6.
- Bridge lokal Node.js menggunakan @whiskeysockets/baileys.
- Maksimal 3 sesi Baileys, autentikasi QR, penyimpanan sesi di %APPDATA%\LuanyiBlast\baileys_auth.
- Database lama tetap berada di %APPDATA%\LuanyiBlast\luanyi_blast.sqlite3.

PERSIAPAN
1. Instal Python 3.11+.
2. Instal Node.js LTS.
3. Ekstrak ZIP ke folder biasa.
4. Jalankan run.bat. Paket Python dan Baileys akan dipasang pada proses pertama (perlu internet).
5. Buka menu Akun WhatsApp dan hubungkan akun melalui QR.

PENGGUNAAN
- Saat pertama kali dibuka, username owner terisi Rini04; masukkan kata sandi (minimal 8 karakter).
- Worker dapat mendaftar dari layar login melalui formulir bertahap berisi nama, akun, referral opsional, dan tujuan pencairan. Akun disimpan lokal di komputer ini; pendaftaran tidak tersinkron ke perangkat lain.
- Data rekening/e-wallet disimpan di database lokal dan belum dienkripsi khusus. Lindungi komputer, folder data aplikasi, serta salinan cadangannya.
- Owner mengatur tarif komisi per pesan di menu Users. Tarif yang berlaku saat pesan diterima WhatsApp disimpan pada catatan komisi worker.
- Worker dapat melihat saldo dan mengajukan withdraw dari menu Wallet. Owner memeriksa tujuan transfer di menu Withdrawals, membayar secara manual melalui bank/e-wallet, lalu menandai pengajuan dibayar atau ditolak.
- Impor kontak TXT/CSV.
- Simpan template pada menu Template Pesan. Placeholder yang didukung: {nama} dan {nomor}.
- Pilih akun yang sudah CONNECTED, template, batas sesi, dan jeda.
- Siapkan antrean. Tombol KIRIM PESAN INI mengirim hanya penerima yang sedang ditampilkan.
- Hasil diterima oleh sesi pengirim dicatat otomatis sebagai TERKIRIM; kegagalan dicatat sebagai GAGAL.
- Nomor dengan status BERHASIL/TERKIRIM/DELIVERED/READ tidak dimasukkan ulang ke antrean lintas akun.

BATASAN DAN PERINGATAN
- Build ini tidak menjalankan pengiriman massal otomatis atau pengiriman serentak lintas akun. Setiap pesan memerlukan tindakan KIRIM PESAN INI dari operator.
- TERKIRIM berarti Baileys menerima permintaan kirim dari sesi pengirim; bukan bukti pesan sudah sampai atau dibaca. Status DELIVERED/READ tersedia dari bridge, tetapi belum ditampilkan sebagai sinkronisasi realtime pada dashboard.
- Withdraw versi desktop tidak mengirim pembayaran otomatis. Saldo lama tidak dihitung retroaktif; komisi mulai dicatat setelah owner menetapkan tarif.
- Baileys adalah library tidak resmi, tidak didukung Meta, dan dapat berhenti bekerja atau menyebabkan pembatasan akun. Jangan gunakan untuk spam. Kirim hanya kepada orang yang meminta/mengizinkan pesan, patuhi opt-out, serta kebijakan WhatsApp.
- Jangan hapus folder %APPDATA%\LuanyiBlast karena berisi database dan kredensial sesi.
- Paket ini adalah kode sumber, bukan EXE.
