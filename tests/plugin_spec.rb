# frozen_string_literal: true

require 'zlib'

# Rendering tests, run with `bin/trmnlp test` (add `--report report` for a page of every screen it drew).
# Docs: https://github.com/usetrmnl/trmnlp/blob/main/docs/testing.md
RSpec.describe 'Cinema' do
  let(:programme) { Zlib::GzipReader.open(File.join(__dir__, 'fixtures', 'cinema_leipzig.html.gz'), &:read) }

  # Mocks only answer the transform's requests; the page loads images itself, so the poster is inlined
  let(:poster_url) { "data:image/png;base64,#{[File.binread(File.join(__dir__, 'fixtures', 'poster.png'))].pack('m0')}" }

  let(:film) do
    { name: 'Film', releaseYear: 2026, rating: 3.94,
      links: [{ type: 'letterboxd', url: 'https://letterboxd.com/film/film/' }, { type: 'tmdb', id: '1' }],
      poster: { sizes: [{ width: 300, height: 450, url: poster_url }] } }
  end

  let(:watched) do
    <<~XML
      <?xml version="1.0" encoding="utf-8"?>
      <rss xmlns:letterboxd="https://letterboxd.com" xmlns:tmdb="https://themoviedb.org"><channel>
        <item><letterboxd:watchedDate>2026-10-01</letterboxd:watchedDate><tmdb:movieId>2</tmdb:movieId></item>
        <item><letterboxd:watchedDate>2026-10-02</letterboxd:watchedDate><tmdb:tvId>3</tmdb:tvId></item>
      </channel></rss>
    XML
  end

  # Canned answers for cinema.de and Letterboxd. Header names must be lowercase to replace trmnlp's
  # default content-type instead of adding a second one.
  let(:mocks) do
    {
      'https://www.cinema.de/kino/kinoprogramm/*' => { body: programme, headers: { 'content-type' => 'text/html; charset=utf-8' } },
      'https://api.letterboxd.com/api/v0/search*' => { json: { items: [{ score: 1, film: }] } },
      'https://letterboxd.com/*/rss/' => { body: watched, headers: { 'content-type' => 'application/rss+xml' } },
      'https://letterboxd.com/*/film/*' => { status: 404, body: 'Not Found' }
    }
  end

  let(:custom_fields) { { city: 'Leipzig', hide_watched: 'true', letterboxd_username: 'someone' } }

  # No `now:` on purpose: a frozen clock (libfaketime) made every transform run several seconds slower on
  # GitHub's runners. The tests don't need one: once the saved programme's showtimes have passed, the
  # transform asks for tomorrow's programme, which the mock answers with the same page.

  # Every view on TRMNL's devices, a failing API and every select option, checked for page errors and leaked values.
  it_behaves_like 'a publishable recipe'

  it 'shows the best films of the day: three on TRMNL OG, four on TRMNL X' do
    screen = trmnl.render(view: 'full', device: 'og_plus', mocks:, custom_fields:)
    expect(screen.result.data['movies'].size).to eq(4)
    expect(screen).to have_css('.movie', count: 3)
    expect(screen).to have_text('Leipzig').and have_text('3.9')
    expect(trmnl.render(view: 'full', device: 'v2', mocks:, custom_fields:)).to have_css('.movie', count: 4)
  end

  it 'stays within the limits when Letterboxd is slow' do
    slow = mocks.merge('https://api.letterboxd.com/api/v0/search*' => { json: { items: [{ score: 1, film: }] }, delay: 2 })
    run = trmnl.transform(mocks: slow, custom_fields:)
    expect(run).to stay_within_serverless_limits
    expect(run.error).to be_nil
    expect(run.data['movies'].size).to eq(4)
  end

  it "fits the date next to tomorrow's title in portrait" do
    over = programme.gsub(/(cinde-tag[^>]*>\s*)\d\d:\d\d/, '\100:00') # today's showtimes are all over
    cinema = { 'https://www.cinema.de/kino/kinoprogramm/*' => [{ body: over }, { body: programme }] }
    screen = trmnl.render(view: 'full', device: 'og_plus', orientation: :portrait, custom_fields:,
                          mocks: mocks.merge(cinema))
    expect(screen).to have_text('Tomorrow in Theaters')
    expect(screen).to have_no_overlapping_text
  end

  it 'keeps the columns equally wide and hyphenates only words longer than a column' do
    film = { title: 'Die Muppets Weihnachtsgeschichte', rating: 4.1, poster_url:,
             cinemas: [{ cinema: 'Kinobar "Prager Frühling"', screenings: [{ time: '17:00', tags: [] }] }] }
    # "Weihnachtsmann" fits a column on its own, "Weihnachtsgeschichte" only on TRMNL X
    movies = ['Als der Weihnachtsmann vom Himmel fiel', film[:title], 'Lebewohl, meine Konkubine', 'Wild Horse Nine']
             .map { film.merge(title: it) }
    data = { city: 'Leipzig', day: 'today', date: '2026-12-23', today: '2026-12-23', updated_at: '11:48', movies:, error: '' }
    { 'og_plus' => [film[:title]], 'v2' => [] }.each do |device, hyphenated|
      screen = trmnl.render(view: 'full', device:, data:, transform: false)
      widths = screen.evaluate(<<~JS)
        [...document.querySelectorAll('.movie')].filter((movie) => movie.offsetParent)
          .map((movie) => [movie, movie.querySelector('.movie__title')].map((el) => el.getBoundingClientRect().width))
      JS
      expect(widths.flatten.minmax.reduce(:-).abs).to be < 0.5, "#{device}: card and title widths #{widths}"
      expect(screen).to have_no_overflow
      titles = screen.evaluate("[...document.querySelectorAll('.movie__title .hyphenate')].filter((t) => t.offsetParent)" \
                               '.map((t) => t.getAttribute("data-clamp-original") || t.textContent.trim())')
      expect(titles).to eq(hyphenated), "#{device}: hyphenated #{titles}"
    end
  end

  it 'explains an unknown city' do
    screen = trmnl.render(view: 'full', device: 'og_plus', custom_fields: { city: 'Gibtsnicht' },
                          mocks: { 'https://www.cinema.de/*' => { status: 404, body: 'not found' } })
    expect(screen).to have_text("cinema.de has no cinemas for 'gibtsnicht'")
  end
end
