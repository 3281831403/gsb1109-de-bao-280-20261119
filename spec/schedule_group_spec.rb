
#
# Specifying schedule groups (versioned cron + params swap)
#

require 'spec_helper'


describe Rufus::Scheduler::ScheduleGroup do

  before :each do

    # a single worker makes the queue state deterministic
    @scheduler = Rufus::Scheduler.new(frequency: 0.05, max_work_threads: 1)
  end

  after :each do

    @scheduler.shutdown if @scheduler.uptime
  end

  def zt(s)

    Rufus::Scheduler::EoTime.new(Time.utc(*s), 'UTC')
  end

  def group(cronline, params, &block)

    block ||= proc { |job| }
    @scheduler.schedule_group(
      :collect, cronline, :params => params, &block)
  end

  # Occupies a work thread until the returned queue is pushed to. The
  # returned queue is ready to use once a worker has started the blocker.
  def block_a_worker

    gate = Queue.new
    entered = Queue.new
    @scheduler.in(0.01) { entered << true; gate.pop }
    entered.pop(:timeout => 10)

    gate
  end

  def drain(queue, count=1, timeout=10)

    Array.new(count) { queue.pop(:timeout => timeout) }
  end

  describe '#schedule_group' do

    it 'keeps the standalone cron API working alongside groups' do

      hits = Queue.new

      j = @scheduler.cron('* * * * * *') { hits << :cron }
      g = group('* * * * * *', :src => 'a') { hits << :group }

      expect(j).to be_a(String)
      expect(g).to be_a(Rufus::Scheduler::ScheduleGroup)
      expect(g.version).to eq(1)
      expect(g.params).to eq(:src => 'a')
    end

    it 'raises on an invalid cron and keeps the previous configuration' do

      g = group('0 2 * * *', :src => 'old', :part => 'p0')

      expect {
        g.replace(:cron => 'not a cron', :params => { :src => 'nope' })
      }.to raise_error(ArgumentError)

      expect(g.version).to eq(1)
      expect(g.cron).to eq('0 2 * * *')
      expect(g.params).to eq(:src => 'old', :part => 'p0')
    end

    it 'refuses to replace once the scheduler is down' do

      g = group('0 2 * * * UTC', :src => 'old')

      @scheduler.shutdown

      expect {
        g.replace(:cron => '0 3 * * * UTC', :params => { :src => 'new' })
      }.to raise_error(Rufus::Scheduler::NotRunningError)

      expect(g.version).to eq(1)
      expect(g.params).to eq(:src => 'old')
    end

    it 'replaces cron and params as one unit' do

      g = group('0 2 * * * UTC', :src => 'old', :part => 'p0')

      g.replace(:cron => '0 3 * * * UTC', :params => { :src => 'new', :part => 'p1' })

      expect(g.version).to eq(2)
      expect(g.cron).to eq('0 3 * * * UTC')
      expect(g.params).to eq(:src => 'new', :part => 'p1')
      expect(g.next_window_from(zt([ 2026, 1, 1, 2, 30, 0 ])).strftime('%T'))
        .to eq('03:00:00')
    end
  end

  describe 'an admitted delivery' do

    it 'keeps its old params when a swap happens while it runs' do

      entered = Queue.new
      release = Queue.new
      seen = Queue.new

      g = group('0 * * * *', :src => 'old', :part => 'p0') do |job|
        seen << [ job.version, job.params ]
        entered << true
        release.pop
      end

      window = zt([ 2026, 1, 1, 12, 0, 0 ])
      g.emit(window)

      drain(entered)

      g.replace(:cron => '0 * * * *', :params => { :src => 'new', :part => 'p1' })

      release << true

      version, params = drain(seen).first

      expect(version).to eq(1)
      expect(params).to eq(:src => 'old', :part => 'p0')

      expect(g.attribution(window)).to include(:state => :admitted, :version => 1)
      expect(g.report(window)[:attribution][:params])
        .to eq(:src => 'old', :part => 'p0')
    end

    it 'reports a completion against the version it was admitted with' do

      seen = Queue.new

      g = group('0 * * * *', :src => 'old') { |job| seen << [ job.version, job.params ] }

      window = zt([ 2026, 1, 1, 12, 0, 0 ])
      g.emit(window)
      drain(seen)

      wait_until { g.report[:completions].size == 1 }

      g.replace(:cron => '0 * * * *', :params => { :src => 'new' })

      wait_until { g.report[:completions].size == 1 && g.version == 2 }

      completion = g.report[:completions].first
      expect(completion[:version]).to eq(1)
    end
  end

  describe 'a queued delivery' do

    it 'is re-bound, as a whole, when the new rule covers its window' do

      gate = block_a_worker
      seen = Queue.new

      g = group('0 * * * *', :src => 'old', :part => 'p0') do |job|
        seen << [ job.version, job.params, job.window ]
      end

      window = zt([ 2026, 1, 1, 12, 0, 0 ])
      d = g.emit(window)

      expect(d.version).to eq(1)
      expect(d.params).to be_nil
      expect(g.attribution(window)).to include(:state => :queued, :version => 1)

      g.replace(:cron => '0 * * * *', :params => { :src => 'new', :part => 'p1' })

      expect(d.version).to eq(2)
      expect(d.params).to eq(:src => 'new', :part => 'p1')
      expect(g.attribution(window))
        .to include(:state => :queued, :version => 2)
      expect(g.report[:supersessions].size).to eq(1)

      gate << true

      version, params, w = drain(seen).first

      expect(version).to eq(2)
      expect(params).to eq(:src => 'new', :part => 'p1')
      expect(w.to_f).to eq(window.to_f)
      expect(g.attribution(window)).to include(:state => :admitted, :version => 2)
    end

    it 'is cancelled when the new rule no longer covers its window' do

      gate = block_a_worker
      seen = Queue.new

      g = group('0 * * * *', :src => 'old') { |job| seen << job.window }

      window = zt([ 2026, 1, 1, 12, 0, 0 ])
      g.emit(window)

      g.replace(:cron => '0 3 * * * UTC', :params => { :src => 'new' })

      gate << true
      wait_until { @scheduler.work_threads(:vacant).size == 1 }

      expect(seen.size).to eq(0)

      att = g.attribution(window)
      expect(att[:state]).to eq(:cancelled)
      expect(att[:reason]).to eq(:superseded_by_version)
      expect(att[:version]).to eq(1)

      c = g.report[:cancellations].first
      expect(c[:window].to_f).to eq(window.to_f)
      expect(c[:queue_position]).to eq(0)
      expect(c[:claimed]).to eq(false)
      expect(c[:queued_at]).to be_a(Rufus::Scheduler::EoTime)
    end
  end

  describe 'the worker claim vs the swap ordering' do

    #
    # The admission gate is the linearization point: the delivery that is
    # admitted first fixes the whole parameter set, whatever the swap does
    # afterwards.
    #
    def run_scenario(admit_first)

      claimed = Queue.new
      go = Queue.new
      seen = Queue.new

      g = group('0 * * * *', :src => 'old', :part => 'p0') do |job|
        seen << [ job.version, job.params, job.window ]
      end

      g.before_admission do |delivery|
        claimed << delivery
        go.pop
      end

      gate = block_a_worker

      window = zt([ 2026, 1, 1, 12, 0, 0 ])
      g.emit(window)
      expect(g.attribution(window)[:state]).to eq(:queued)

      gate << true
      expect(drain(claimed).first.window.to_f).to eq(window.to_f)
      expect(g.attribution(window)[:state]).to eq(:claimed)

      if admit_first

        go << true
        wait_until { g.attribution(window)[:state] == :admitted }

        g.replace(
          :cron => '0 * * * *', :params => { :src => 'new', :part => 'p1' })

      else

        g.replace(
          :cron => '0 * * * *', :params => { :src => 'new', :part => 'p1' })

        go << true
      end

      gate << true

      version, params, _ = drain(seen).first

      [ version, params ]
    end

    it 'runs the old version when the worker is admitted before the swap' do

      version, params = run_scenario(true)

      expect(version).to eq(1)
      expect(params).to eq(:src => 'old', :part => 'p0')
    end

    it 'runs the new version when the swap lands before the worker admits' do

      version, params = run_scenario(false)

      expect(version).to eq(2)
      expect(params).to eq(:src => 'new', :part => 'p1')
    end
  end

  describe 'the enqueue vs the swap (invalid then valid update)' do

    it 'does not interrupt the old rhythm on an invalid update' do

      seen = Queue.new

      g = group('0 * * * * UTC', :src => 'old', :part => 'p0') do |job|
        seen << [ job.version, job.params ]
      end

      expect {
        g.replace(:cron => 'not a cron', :params => { :src => 'x' })
      }.to raise_error(ArgumentError)

      # the old rule keeps enqueueing and running
      w1 = zt([ 2026, 1, 1, 12, 0, 0 ])
      w2 = zt([ 2026, 1, 1, 13, 0, 0 ])
      g.emit(w1)
      g.emit(w2)

      firsts = drain(seen, 2)

      expect(firsts.map { |v, p| [ v, p ] }).to eq(
        [ [ 1, { :src => 'old', :part => 'p0' } ],
          [ 1, { :src => 'old', :part => 'p0' } ] ])

      expect(g.version).to eq(1)
      expect(g.params).to eq(:src => 'old', :part => 'p0')
      expect(g.report[:cancellations]).to eq([])
    end

    it 're-binds a queued boundary window once, under the new version' do

      hits = Queue.new
      gate = block_a_worker

      g = group('0 * * * * UTC', :src => 'old', :part => 'p0') do |job|
        hits << [ job.version, job.params, job.window ]
      end

      now = Rufus::Scheduler::EoTime.now
      cron = Fugit.do_parse_cron('0 * * * * UTC')
      boundary = cron.previous_time(now)

      # the boundary window is queued but not claimed yet
      blocked = g.emit(boundary)
      expect(blocked.version).to eq(1)
      expect(g.attribution(boundary)).to include(:state => :queued, :version => 1)

      g.replace(
        :cron => '0 * * * * UTC', :params => { :src => 'new', :part => 'p1' })

      expect(blocked.version).to eq(2)
      expect(blocked.params).to eq(:src => 'new', :part => 'p1')
      expect(g.attribution(boundary)).to include(:state => :queued, :version => 2)

      gate << true

      wait_until { g.attribution(boundary)[:state] == :admitted }

      att = g.attribution(boundary)
      expect(att[:state]).to eq(:admitted)
      expect(att[:version]).to eq(2)
      expect(att[:params]).to eq(:src => 'new', :part => 'p1')

      expect(g.report[:admissions].size).to eq(1)
      expect(g.report[:admissions].first[:window].to_f).to eq(boundary.to_f)
      expect(g.report[:cancellations]).to eq([])

      version, params, w = drain(hits).first
      expect(version).to eq(2)
      expect(params).to eq(:src => 'new', :part => 'p1')
      expect(w.to_f).to eq(boundary.to_f)

      # the new rule's own next window remains the only future tick
      expect(g.next_window.to_f).to eq(cron.next_time(now).to_f)
    end

    it 'carries a due, not yet emitted window across the swap' do

      seen = Queue.new

      g = group('0 * * * * UTC', :src => 'old') { |job| seen << [ job.version, job.params ] }

      boundary = zt([ 2026, 1, 1, 12, 0, 0 ])

      # the scheduler loop is stopped, simulate its armed window being due
      @scheduler.pause
      g.instance_variable_get(:@gate).synchronize do
        g.instance_variable_set(:@armed_next_window, boundary)
      end

      g.replace(:cron => '0 * * * * UTC', :params => { :src => 'new' })

      # the swap queued exactly the same window, under the new version
      pending = g.report[:pending]
      expect(pending.size).to eq(1)
      expect(pending.first[:window].to_f).to eq(boundary.to_f)
      expect(pending.first[:version]).to eq(2)

      @scheduler.resume

      expect(drain(seen).first).to eq([ 2, { :src => 'new' } ])
      expect(g.attribution(boundary)).to include(:state => :admitted, :version => 2)
      expect(g.report[:admissions].size).to eq(1)
    end
  end

  describe 'an invalid update hitting the enqueue, then a valid one' do

    it 'leaves the queue and the rhythm intact on the invalid attempt' do

      gate = block_a_worker
      seen = Queue.new

      g = group('0 * * * * UTC', :src => 'old', :part => 'p0') do |job|
        seen << [ job.version, job.params, job.window ]
      end

      boundary = zt([ 2026, 1, 1, 12, 0, 0 ])
      d = g.emit(boundary)
      expect(d.version).to eq(1)

      expect {
        g.replace(:cron => 'garbage', :params => { :src => 'bogus' })
      }.to raise_error(ArgumentError)

      expect(d.version).to eq(1)
      expect(d.params).to be_nil
      expect(g.attribution(boundary)[:state]).to eq(:queued)
      expect(g.report[:cancellations]).to eq([])
      expect(g.report[:supersessions]).to eq([])

      g.replace(
        :cron => '0 * * * * UTC', :params => { :src => 'new', :part => 'p1' })

      expect(d.version).to eq(2)
      expect(d.params).to eq(:src => 'new', :part => 'p1')

      gate << true

      version, params, window = drain(seen).first

      expect(version).to eq(2)
      expect(params).to eq(:src => 'new', :part => 'p1')
      expect(window.to_f).to eq(boundary.to_f)

      expect(g.report[:admissions].size).to eq(1)
      expect(g.attribution(boundary))
        .to include(:state => :admitted, :version => 2)
    end
  end

  describe 'delayed completion' do

    it 'does not overwrite the next window of the new configuration' do

      entered = Queue.new
      release = Queue.new
      seen = Queue.new

      g = group('0 * * * * UTC', :src => 'old') do |job|
        seen << [ job.version, job.window ]
        if job.version == 1
          entered << true
          release.pop
        end
      end

      first = zt([ 2026, 1, 1, 12, 0, 0 ])
      g.emit(first)

      drain(entered)

      # the old window is admitted and running; swap while it is running
      g.replace(
        :cron => '0 * * * * UTC', :params => { :src => 'new' })

      second = g.next_window_from(zt([ 2026, 1, 1, 12, 30, 0 ]))
      g.emit(second)

      drain(seen)

      release << true

      wait_until do
        g.report[:completions].size == 2
      end

      report = g.report

      expect(report[:attribution]).to be_nil
      expect(report[:admissions].map { |a| [ a[:window].to_f, a[:version] ] })
        .to eq([ [ first.to_f, 1 ], [ second.to_f, 2 ] ])

      expect(report[:completions].map { |c| [ c[:window].to_f, c[:version] ] }.sort)
        .to eq([ [ first.to_f, 1 ], [ second.to_f, 2 ] ].sort)

      # the late completion of the old window does not leak into the next one
      expect(g.attribution(second))
        .to include(:state => :admitted, :version => 2)

      # the next scheduled window belongs to the new rule
      expect(g.next_window_from(zt([ 2026, 1, 1, 12, 30, 0 ])).to_f)
        .to eq(second.to_f)
    end
  end
end
