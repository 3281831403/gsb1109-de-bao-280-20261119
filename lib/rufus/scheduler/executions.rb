class Rufus::Scheduler::SourceGate

  attr_reader :name
  attr_accessor :limit

  attr_reader :reserved
  attr_reader :running
  attr_reader :peak

  def initialize(name, limit)

    @name = name
    @limit = limit

    @reserved = 0
    @running = 0
    @peak = 0

    @mutex = Mutex.new
  end

  def available?

    @mutex.synchronize { @reserved + @running < @limit }
  end

  def reserve

    @mutex.synchronize { @reserved += 1 }
  end

  def unreserve

    @mutex.synchronize { @reserved -= 1 if @reserved > 0 }
  end

  def begin_run

    @mutex.synchronize do
      @reserved -= 1 if @reserved > 0
      @running += 1
      @peak = @running if @running > @peak
    end
  end

  def finish_run

    @mutex.synchronize { @running -= 1 if @running > 0 }
  end

  def stats

    @mutex.synchronize do
      {
        :name => @name,
        :limit => @limit,
        :reserved => @reserved,
        :running => @running,
        :in_flight => @reserved + @running,
        :peak => @peak
      }
    end
  end
end

class Rufus::Scheduler::Execution

  PENDING = :pending
  ASSIGNED = :assigned
  RUNNING = :running
  FINISHED = :finished
  CANCELLED = :cancelled

  attr_reader :job
  attr_reader :time
  attr_reader :sequence
  attr_reader :gates

  attr_reader :state
  attr_reader :started_at
  attr_reader :finished_at
  attr_reader :started_wall
  attr_reader :finished_wall
  attr_reader :error

  def initialize(job, time, sequence, gates)

    @job = job
    @time = time
    @sequence = sequence
    @gates = gates

    @state = PENDING
    @started_at = nil
    @finished_at = nil
    @started_wall = nil
    @finished_wall = nil
    @error = nil

    @gates_reserved = false
  end

  def source

    @job.source
  end

  def source_key

    source.nil? ? nil : source.to_s
  end

  def pending?

    @state == PENDING
  end

  def assigned?

    @state == ASSIGNED
  end

  def running?

    @state == RUNNING
  end

  def finished?

    @state == FINISHED
  end

  def cancelled?

    @state == CANCELLED
  end

  def waiting?

    pending? || assigned?
  end

  def job_overlap_allowed?(executions)

    return true unless @job.opts[:overlap] == false

    executions.none? do |e|
      e != self && e.job == @job && ! e.finished? && ! e.cancelled?
    end
  end

  def cancel

    return false if running? || finished? || cancelled?

    unreserve_gates
    @state = CANCELLED
    true
  end

  def mark_assigned

    @state = ASSIGNED
    reserve_gates
  end

  def reserve_gates

    return if @gates_reserved

    @gates.each(&:reserve)
    @gates_reserved = true
  end

  def mark_running

    reserve_gates

    @state = RUNNING
    @started_at = Rufus::Scheduler.monow
    @started_wall = Time.now

    @gates.each(&:begin_run)
    @gates_reserved = false
  end

  def mark_finished

    @state = FINISHED
    @finished_at = Rufus::Scheduler.monow
    @finished_wall = Time.now

    @gates.each(&:finish_run)
    unreserve_gates
  end

  def record_error(err)

    @error ||= err
  end

  def to_h

    {
      :job_id => @job.job_id,
      :source => source,
      :sequence => @sequence,
      :state => @state,
      :started_at => @started_at,
      :finished_at => @finished_at,
      :started => @started_wall,
      :finished => @finished_wall,
      :error => @error
    }
  end

  protected

  def unreserve_gates

    return unless @gates_reserved

    @gates.each(&:unreserve)
    @gates_reserved = false
  end
end
