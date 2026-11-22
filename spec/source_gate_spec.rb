require 'spec_helper'

describe Rufus::Scheduler do

  describe 'per-source execution gates' do

    def gate_for(scheduler, name)

      scheduler.source_stats.find { |s| s[:name] == name.to_s }
    end

    def gate_running(scheduler, name)

      s = gate_for(scheduler, name)
      s ? s[:running] : 0
    end

    def run_scenario(a1_error: false, cancel_delay: 0.1)

      scheduler =
        Rufus::Scheduler.new(
          max_work_threads: 2,
          source_limits: { 'A' => 1, 'B' => 1 })

      scheduler.stderr = StringIO.new

      events = []
      started_a1 = Queue.new
      release_a1 = Queue.new
      a1_error = a1_error

      begin
        a1 =
          scheduler.schedule_in('0s', source: 'A') do
            events << [ :a1, :start ]
            started_a1 << :a1
            release_a1.pop
            fail 'a1 blew up' if a1_error
            events << [ :a1, :finish ]
          end

        wait_until { started_a1.size == 1 }
        wait_until { gate_running(scheduler, 'A') == 1 }

        a2 = scheduler.schedule_in('0s', source: 'A') { events << [ :a2, :start ] }
        a3 = scheduler.schedule_in('0s', source: 'A') do
          events << [ :a3, :start ]
          sleep 0.1
          events << [ :a3, :finish ]
        end

        sleep 0.05

        expect(a1.running?).to eq(true)
        expect(a2.running?).to eq(false)
        expect(a3.running?).to eq(false)
        expect(scheduler.work_threads.size).to eq(1)

        b1 = scheduler.schedule_in('0s', source: 'B') do
          events << [ :b1, :start ]
          events << [ :b1, :finish ]
        end

        wait_until { gate_running(scheduler, 'B') == 0 && b1.running? == false }
        wait_until { events.include?([ :b1, :finish ]) }

        expect(events.include?([ :b1, :start ])).to eq(true)
        expect(a1.running?).to eq(true)
        expect(gate_running(scheduler, 'A')).to eq(1)

        sleep cancel_delay
        a2.unschedule

        plain = scheduler.schedule_in('0s') do
          events << [ :plain, :start ]
          events << [ :plain, :finish ]
        end

        wait_until { events.include?([ :plain, :finish ]) }

        release_a1 << :go

        wait_until { gate_running(scheduler, 'A') == 0 }

        a4 = scheduler.schedule_in('0s', source: 'A') do
          events << [ :a4, :start ]
          events << [ :a4, :finish ]
        end

        wait_until { events.include?([ :a4, :finish ]) }

        expect(a2.executions).to eq([])
        expect(events.include?([ :a2, :start ])).to eq(false)

        a_runs =
          [ a1, a3, a4 ]
            .flat_map(&:executions)
            .sort_by { |e| e[:started_at] }

        expect(a_runs.size).to eq(3)
        expect(a_runs.map { |e| e[:state] }).to eq([ :finished ] * 3)
        expect(a_runs.map { |e| e[:started] })
          .to eq(a_runs.map { |e| e[:started] }.sort)
        expect(a_runs[0][:finished_at]).to be <= a_runs[1][:started_at]
        expect(a_runs[1][:finished_at]).to be <= a_runs[2][:started_at]

        starts = events.select { |(_, k)| k == :start }.map(&:first)
        expect(starts.index(:a1)).to be < starts.index(:a3)
        expect(starts.index(:a3)).to be < starts.index(:a4)

        expect(gate_for(scheduler, 'A')[:peak]).to eq(1)
        expect(gate_for(scheduler, 'B')[:peak]).to eq(1)

        expect(scheduler.work_threads.size).to be <= 2
        expect(plain.executions).to eq([])
        expect(plain.running?).to eq(false)

        [ events, scheduler.source_stats ]
      ensure
        release_a1 << :go
        scheduler.shutdown(:kill)
      end
    end

    it 'shares one permit among different job ids of the same source' do

      events, stats = run_scenario

      expect(events.map(&:first)).to eq(
        [ :a1, :b1, :b1, :plain, :plain, :a1, :a3, :a3, :a4, :a4 ])

      expect(stats.find { |s| s[:name] == 'A' }[:peak]).to eq(1)
    end

    it 'keeps the earliest still-valid waiter when a waiter is cancelled' do

      [ 0.02, 0.15, 0.3 ].each do |cancel_delay|

        events, = run_scenario(cancel_delay: cancel_delay)

        expect(events.include?([ :a2, :start ])).to eq(false)
        expect(events.include?([ :a3, :start ])).to eq(true)
      end
    end

    it 'returns the permit when the running job raises' do

      events, stats = run_scenario(a1_error: true)

      expect(events.include?([ :a3, :finish ])).to eq(true)
      expect(events.include?([ :a4, :finish ])).to eq(true)

      a = stats.find { |s| s[:name] == 'A' }

      expect(a[:running]).to eq(0)
      expect(a[:in_flight]).to eq(0)

      a_runs =
        events.each_with_index
          .select { |(name, kind), _| name == :a3 && kind == :start }

      expect(a_runs.size).to eq(1)
    end

    it 'does not hold a worker per waiting source job' do

      scheduler =
        Rufus::Scheduler.new(
          max_work_threads: 2,
          source_limits: { 'A' => 1, 'B' => 1 })

      scheduler.stderr = StringIO.new

      entered = Queue.new
      release = Queue.new
      done = Queue.new

      begin
        a1 =
          scheduler.schedule_in('0s', source: 'A') do
            entered << :a1
            release.pop
            done << :a1
          end

        wait_until { entered.size == 1 }

        5.times do
          scheduler.schedule_in('0s', source: 'A') { done << :a }
        end

        b1 =
          scheduler.schedule_in('0s', source: 'B') do
            done << :b1
          end

        wait_until { done.size >= 1 }

        expect(done.pop).to eq(:b1)
        expect(scheduler.work_threads.size).to eq(2)
        expect(scheduler.work_threads(:active).size).to eq(1)

        release << :go

        wait_until { done.size >= 2 }

        expect(a1.executions.first[:state]).to eq(:finished)
        expect(b1.executions.first[:state]).to eq(:finished)
      ensure
        release << :go
        scheduler.shutdown(:kill)
      end
    end

    it 'applies overlap: false to one job id while another id shares its source' do

      scheduler =
        Rufus::Scheduler.new(
          frequency: 0.1,
          max_work_threads: 3,
          source_limits: { 'A' => 2 })

      scheduler.stderr = StringIO.new

      runs = Queue.new
      other_started = Queue.new
      release_other = Queue.new

      begin
        job =
          scheduler.schedule_every(
            '0.2s', source: 'A', overlap: false) do
              runs << :run
              sleep 0.35
            end

        other =
          scheduler.schedule_in('0s', source: 'A') do
            other_started << :other
            release_other.pop
          end

        wait_until { other_started.size == 1 }
        wait_until { runs.size >= 2 }

        expect(other.running?).to eq(true)
        expect(gate_for(scheduler, 'A')[:running]).to eq(2)

        runs_a = job.executions.sort_by { |e| e[:started_at] }

        runs_a.each_cons(2) do |prev, nxt|
          expect(nxt[:started_at]).to be >= prev[:finished_at]
        end
      ensure
        release_other << :go
        scheduler.shutdown(:kill)
      end
    end
  end
end
